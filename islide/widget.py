"""Slide viewer widget.

:class:`SlideViewer` is a custom Jupyter widget (``DOMWidget`` subclass;
see docs/DESIGN.md §6, §7). The JS ``SlideView`` owns a canvas compositor and
mouse/keyboard input; Python owns the slide, plans/fetches/caches/encodes
tiles and pushes them as data URLs plus level-space geometry. Viewport
changes flow back through the ``viewport`` trait (debounced by the view).
Slide opening happens synchronously in the constructor: by the time
``SlideViewer(...)`` returns, the slide is open (or the constructor raised),
so the widget's first sync to the frontend already carries the full state.

Pipeline: ``plan_viewport`` -> per-chunk ``fetch_chunk`` (``TileCache``
lookup, one ``read_region`` per chunk, tiles encoded to data URLs).
"""
from __future__ import annotations

import json
import math
import threading
import warnings
from pathlib import Path
from typing import Any

import ipywidgets as widgets
from PIL import Image, ImageChops
from traitlets import Bool, Dict, Float, Int, List, TraitError, Unicode, validate

from .annotations import apply_edit, normalize_ring, parse_annotations
from .backend import OpenSlideBackend, _object_path
from .cache import TileCache
from .encode import jpeg_data_url, png_data_url
from .fetch import fetch_chunk
from .plan import Chunk, ReadPlan, level_for_downsample, plan_viewport
from .viewport import SlideMeta, Viewport, fit_zoom

__all__ = ["SlideViewer"]

# The empty canonical annotation document (docs/DESIGN.md §6.3); the
# `annotations` trait default, coerced through the normalizer on access.
_EMPTY_ANNOTATION_DOC = {"type": "FeatureCollection", "features": []}
# Internal planning width for headless use: the JS view reports its own
# actual canvas width in the ``viewport`` wire form, so this only backs
# the pre-attach initial fit (and the ``_vp_current`` fallback). It is
# deliberately not user-settable — the cell's real width is measured by
# the view, never chosen by the user.
DEFAULT_PLANNING_WIDTH = 960
# Wire-boundary zoom bounds. The JS view declares the same pair
# (``MAX_ZOOM`` / ``MIN_ZOOM_PAD`` in ``frontend/view.js``) and clamps its own
# transform to them, so the two sides must agree or the view silently stops
# sending viewports at the extremes (docs/DESIGN.md §6.2).
# ``tests/test_wire_constants.py`` asserts the pair against the JS constants.
MAX_ZOOM = 16.0  # ceiling, in screen px per level-0 px
MIN_ZOOM_PAD = 4  # floor: the canvas' fit zoom divided by this pad

# Default cap on the pixels one ``read_crop`` or the minimap read may load.
# OpenSlide returns 4 bytes per pixel, so this is 400 MB before any copy.
MAX_READ_PIXELS = 100_000_000

# Overlay aspect tolerance: a full-slide image (e.g. a get_thumbnail
# output) matches the slide's aspect ratio up to integer rounding.
_OVERLAY_ASPECT_TOL = 0.01

# Teardown waits at most this long for the background render loop to exit
# before closing the slide handle anyway (docs/DESIGN.md §5.2). A read that
# outlasts it is abnormal (vendor read or a hung I/O path), not a drag.
_TEARDOWN_TIMEOUT = 10.0


def _load_overlay_image(source: str | Path | Image.Image) -> Image.Image:
    """A full-slide overlay source (PNG path or PIL image) as an RGBA image."""
    if isinstance(source, (str, Path)):
        with Image.open(source) as im:
            return im.convert("RGBA")
    if isinstance(source, Image.Image):
        return source.convert("RGBA")
    raise TypeError("source must be a PNG file path or a PIL image")


def _check_overlay_aspect(img: Image.Image, slide_w: int, slide_h: int) -> None:
    """The overlay is stretched over the whole slide, so its aspect ratio
    must match the slide's (within the rounding tolerance)."""
    ratio = (img.width * slide_h) / (img.height * slide_w)
    if abs(ratio - 1.0) > _OVERLAY_ASPECT_TOL:
        raise ValueError(
            "overlay aspect ratio does not match the slide "
            f"({img.width}×{img.height} vs {slide_w}×{slide_h}); "
            "expected a full-slide image (e.g. a get_thumbnail output)"
        )


def _wire_float(value: Any) -> float | None:
    """A finite float from a wire/API value, or ``None`` if it is not one.

    Rejects bools, strings, NaN and infinities: a viewport carrying any of
    those reaches tile planning, which divides by ``zoom`` and floors
    level-px offsets into ints — i.e. raises in the render thread.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _wire_pos_int(value: Any) -> int | None:
    """A positive int from a wire/API value, or ``None`` if it is not one."""
    f = _wire_float(value)
    if f is None or f < 1.0:
        return None
    return int(f)


def _validate_transparent_key(
    key: tuple[int, int, int] | None,
) -> tuple[int, int, int] | None:
    """Coerce/validate an overlay transparent-key (RGB triple or None)."""
    if key is None:
        return None
    try:
        r, g, b = (int(c) for c in key)
    except (TypeError, ValueError) as e:
        raise TypeError(
            "transparent must be an (r, g, b) triple or None, got "
            f"{key!r}"
        ) from e
    if not all(0 <= c <= 255 for c in (r, g, b)):
        raise ValueError(f"transparent channels must be in 0..255, got {key!r}")
    return (r, g, b)


def _apply_transparency(img: Image.Image, key: tuple[int, int, int] | None) -> None:
    """Make every pixel exactly equal to the RGB ``key`` fully transparent
    (in place on the RGBA image); every other pixel keeps its own alpha.
    ``None`` keeps the image's own alpha channel untouched.

    PIL-only: the per-channel difference from the key is non-zero in
    exactly one channel per mismatch, so the per-pixel max (lighter of
    lighter) is 0 iff all three match.
    """
    if key is None:
        return
    r, g, b = (int(c) for c in key)
    diff = ImageChops.difference(
        img.convert("RGB"), Image.new("RGB", img.size, (r, g, b))
    )
    dr, dg, db = diff.split()
    mismatch = ImageChops.lighter(ImageChops.lighter(dr, dg), db)
    mask = mismatch.point(lambda v: 255 if v else 0)
    img.putalpha(ImageChops.multiply(img.getchannel("A"), mask))


def _meta_dict(meta: SlideMeta) -> dict:
    return {
        "dimensions": list(meta.dimensions),
        "level_count": meta.level_count,
        "level_downsamples": list(meta.level_downsamples),
        "level_dimensions": [list(d) for d in meta.level_dimensions],
        "mpp": meta.mpp,
        "vendor": meta.vendor,
    }


def _vp_dict(vp: Viewport) -> dict:
    # The viewport wire form: the canvas height is NOT part of it — the
    # `canvas_h` synced trait is the source of truth on both sides
    # (`canvas_w` is: it is JS-owned, the width the view actually has).
    return {
        "cx": vp.cx,
        "cy": vp.cy,
        "zoom": vp.zoom,
        "canvas_w": vp.canvas_w,
    }


def _require_slide_source(path: str | None, slide: Any | None) -> tuple[Any | None, str]:
    """Validate the two ways a slide is provided: a file ``path`` or an
    already-opened, openslide-compatible ``slide`` object (exactly one).

    Returns ``(slide_or_None, path)``; ``path`` is display-only (it may come
    from the slide object itself).
    """
    if path is None and slide is None:
        raise ValueError(
            "provide a slide path or an opened, openslide-compatible slide object"
        )
    if path is not None and slide is not None:
        raise ValueError("provide either a slide path or an opened slide object, not both")
    if slide is not None:
        return slide, _object_path(slide)
    return None, str(path)


class SlideViewer(widgets.DOMWidget):
    """Interactive WSI viewer: canvas compositor, Python-driven tiles.

    Construct with a file path (``SlideViewer(path)``) or, for slide
    libraries that mirror openslide's API over other slide types, with an
    already-opened slide object (``SlideViewer(slide=obj)``) — exactly one
    of the two.

    * Slide opening is synchronous: by the time the constructor returns the
      slide is open (``slide_open`` is ``True`` and the initial viewport and
      tiles are set), or the constructor raised. Displaying the widget right
      after construction is safe — its first sync to the frontend carries the
      full state.
    * ``viewport`` (level-0 center + zoom + canvas size) is the shared
      state. The JS view updates it from mouse/wheel input (debounced);
      :meth:`set_zoom` / :meth:`center_on` update it programmatically.
    * ``tiles`` maps ``"level:tx:ty"`` to a JPEG data URL; ``tile_geo``
      maps the same key to ``[level, ox, oy, cw, ch]`` in level pixels
      (absolute origin of the tile's crop). The view reprojects geometry
      under its local transform, so panning/zooming stays smooth between
      Python round-trips. A render pushes one chunk at a time
      (viewport-center-first; docs/DESIGN.md §6.6.2), so the traits hold
      the *last* chunk (last-event semantics) while the JS view
      accumulates the render's pushes into the full viewport.
    * ``canvas_h`` (synced int, CSS px) is the user-settable on-screen
      viewport height: set it at construction or at runtime
      (``v.canvas_h = 900``). It is the source of truth for canvas
      height on both sides — the JS view applies it to the canvas, and
      the Python observer re-plans the current viewport at the new
      height (it is not part of the ``viewport`` wire form).
    * ``image_cache_max`` (synced int) is the single decoded-tile cache
      cap: the JS view's decoded image cache *and* the kernel's
      :class:`TileCache` (both LRU, same ``level:tx:ty`` keys, counted
      in tiles; ``v.image_cache_max = 2000``, default 1000). Setting it
      at runtime re-limits both caches (a decrease evicts immediately).
    * ``annotation_edit`` (JS->Py last-event slot, docs/DESIGN.md §6.5)
      carries one view edit command (``delete`` / ``set_label`` /
      ``set_color`` / ``set_vertex`` / ``add_vertex``); the Python
      observer applies it with the pure ``apply_edit`` and pushes the
      updated ``annotations`` set.
    """

    # -- widget identity (must match the JS module registered by the
    # JupyterLab extension; see frontend/labextension.js) -------------------
    _model_name = Unicode("SlideModel").tag(sync=True)
    _view_name = Unicode("SlideView").tag(sync=True)
    _model_module = Unicode("jupyter-islide").tag(sync=True)
    _view_module = Unicode("jupyter-islide").tag(sync=True)
    _model_module_version = Unicode("2.1.0").tag(sync=True)
    _view_module_version = Unicode("2.1.0").tag(sync=True)

    # -- synced state (Python <-> JS), see docs/DESIGN.md §7 ---------------------
    slide_open = Bool(False).tag(sync=True)
    meta = Dict(default_value=None, allow_none=True).tag(sync=True)  # SlideMeta as a dict
    viewport = Dict(default_value=None, allow_none=True).tag(sync=True)  # _vp_dict
    canvas_h = Int(540).tag(sync=True)  # on-screen viewport height (CSS px)
    # The single decoded-tile cache cap (tile count): the JS view's decoded
    # image cache and the kernel TileCache (both LRU, same keys).
    image_cache_max = Int(1000).tag(sync=True)

    @validate("canvas_h")
    def _check_canvas_h(self, proposal):
        v = int(proposal["value"])
        if v <= 0:
            raise TraitError("canvas_h must be a positive number of CSS px")
        return v

    @validate("image_cache_max")
    def _check_image_cache_max(self, proposal):
        v = int(proposal["value"])
        if v <= 0:
            raise TraitError("image_cache_max must be a positive int")
        return v

    tiles = Dict({}).tag(sync=True)  # "L:tx:ty" -> JPEG data URL
    tile_geo = Dict({}).tag(sync=True)  # "L:tx:ty" -> [level, ox, oy, cw, ch]
    minimap_img = Unicode("").tag(sync=True)  # whole-slide overview data URL
    # Overlay: a full-slide image (e.g. a model heatmap rendered at the
    # slide's get_thumbnail scale) drawn over the tiles and under the
    # annotations. `overlay_img` is a PNG data URL ("" = no overlay);
    # `overlay_alpha` its opacity in [0, 1].
    overlay_img = Unicode("").tag(sync=True)
    overlay_alpha = Float(0.5).tag(sync=True)

    @validate("overlay_alpha")
    def _check_overlay_alpha(self, proposal):
        v = float(proposal["value"])
        if not 0.0 <= v <= 1.0:
            raise TraitError("overlay_alpha must be in [0, 1]")
        return v
    # The last drawn polygon ring (JS -> Py): an open position list in
    # unclamped level-0 px, or None (the last-event slot; docs/DESIGN.md §6.4).
    # The Python observer is the final authority: valid ring -> append a
    # polygon feature to `annotations` (fresh id, empty properties);
    # degenerate ring -> warn + status, no state change.
    last_polygon = List(default_value=None, allow_none=True).tag(sync=True)
    # The canonical annotation document in level-0 px (Py->JS;
    # the JS view renders it read-only on an overlay canvas; docs/DESIGN.md
    # §6.3): a GeoJSON FeatureCollection of {type, id, geometry,
    # properties} features. Any assignment is coerced through the
    # normalizer (validate below), so the trait always holds the
    # canonical document.
    annotations = Dict(default_value=_EMPTY_ANNOTATION_DOC).tag(sync=True)
    # The last issued annotation edit command (JS -> Py): a
    # {"op": "delete" | "set_label" | "set_color" | "set_vertex" | "add_vertex",
    # "id", ...} object or None (no command yet; docs/DESIGN.md §6.5). The
    # Python observer applies it to `annotations` (pure apply_edit) and
    # pushes the updated set; an unknown/stale id leaves the set untouched
    # (a status note instead). Last-event slot: the trait carries the
    # last issued command (a re-attached view applies it to its own
    # state); the observer is not re-triggered on re-attach.
    annotation_edit = Dict(default_value=None, allow_none=True).tag(sync=True)
    # The attach re-render counter (JS -> Py): the JS view bumps it once
    # per attach (last-event counter, like last_polygon / annotation_edit
    # — the trait carries the last issued command; a re-attached view
    # simply applies it to its own state).
    # A re-attached view seeds its image cache from the traits' current
    # value — the *last* chunk of the last render (per-chunk pushes,
    # docs/DESIGN.md §6.6.2) — and its initial fit-echo can be a no-op on
    # the Python side (traitlets fires no observer for a value-equal
    # set), so the full-set re-render is requested explicitly: the
    # observer schedules a render of the current viewport.
    resync = Int(0).tag(sync=True)
    status = Unicode("").tag(sync=True)

    @validate("annotations")
    def _check_annotations(self, proposal):
        """Coerce any assignment through the normalizer."""
        try:
            return parse_annotations(proposal["value"])
        except ValueError as e:
            raise TraitError(str(e)) from e

    def __init__(
        self,
        path: str | None = None,
        canvas_h: int = 540,
        tile_size: int = 256,
        image_cache_max: int = 1000,
        *,
        slide: Any | None = None,
        jpeg_quality: int = 85,
        max_read_pixels: int | None = MAX_READ_PIXELS,
    ) -> None:
        """Create a viewer from a file path, or from an already-opened
        openslide-compatible object (``slide=``; exactly one of the two).

        ``jpeg_quality`` (1–95) is the JPEG quality of the tile data URLs
        (the minimap/thumbnail keep the default 85).

        ``image_cache_max`` caps the decoded-tile image caches — the
        JS view's decoded images *and* the kernel's :class:`TileCache`
        (both LRU, counted in tiles; set at construction or at runtime
        via ``v.image_cache_max = N``).

        ``max_read_pixels`` caps the pixels loaded by one :meth:`read_crop`
        or by the minimap (OpenSlide's ``get_thumbnail`` reads a whole
        level); a larger read raises ``ValueError`` before anything is
        allocated. ``None`` = no cap.
        """
        super().__init__()
        # Teardown state before anything that can raise, so __del__/close()
        # stay safe on a half-constructed widget.
        self._closed = False
        self.backend: OpenSlideBackend | None = None
        try:
            q = int(jpeg_quality)
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"jpeg_quality must be an int in 1..95, got {jpeg_quality!r}"
            ) from e
        if not 1 <= q <= 95:
            raise ValueError(f"jpeg_quality must be in 1..95, got {jpeg_quality!r}")
        if max_read_pixels is not None and max_read_pixels <= 0:
            raise ValueError(f"max_read_pixels must be > 0 or None, got {max_read_pixels!r}")
        slide_obj, self.path = _require_slide_source(path, slide)
        self._initial_slide = slide_obj
        self._jpeg_quality = q
        self._max_read_pixels = max_read_pixels
        self.canvas_h = int(canvas_h)
        self.image_cache_max = int(image_cache_max)
        self.tile_size = int(tile_size)
        self.cache = TileCache(int(image_cache_max))
        self._meta: SlideMeta | None = None
        self._max_zoom = MAX_ZOOM
        self._render_lock = threading.Lock()
        self._rendering_bg = False
        # Set whenever no render loop is running. The single teardown path
        # waits on it so the slide handle is never freed under an in-flight
        # read (openslide_close() aborts the process if one is outstanding).
        self._render_done = threading.Event()
        self._render_done.set()
        self._render_dirty = False
        self._syncing_viewport = False
        # Last viewport that passed _validated_viewport, and the last bad
        # dict reported (identity), so a bad trait value is reported once.
        self._vp_last_good: Viewport | None = None
        self._vp_last_bad: Any = None
        self.status = "opening slide…"
        # Open the slide synchronously: by the time the constructor returns
        # the widget is fully open (or this raised). Observers are registered
        # first so the initial viewport set / render below behave the same as
        # any later programmatic update.
        self.observe(self._on_viewport_change, names="viewport")
        self.observe(self._on_canvas_h_change, names="canvas_h")
        self.observe(self._on_image_cache_max_change, names="image_cache_max")
        self.observe(self._on_last_polygon_change, names="last_polygon")
        self.observe(self._on_annotation_edit_change, names="annotation_edit")
        self.observe(self._on_resync_change, names="resync")
        try:
            self._open()
        except Exception:
            if slide_obj is not None:
                self.backend = None  # a caller's slide stays open for a retry
            self.close()
            raise

        # Frontend-initiated disposal (e.g. clearing the cell output) sends
        # a comm close without any Python-side dispose hook in ipywidgets 8,
        # and a kernel-side close() likewise does not fire the comm's
        # on_close. Register the handler explicitly so the OpenSlide handle
        # is released on the frontend path too. _close_backend is
        # idempotent, so this is safe whether or not close() was also
        # called from Python.
        if self.comm is not None:
            self.comm.on_close(lambda msg: self._close_backend())

    # ------------------------------------------------------------ open/close
    def _open(self) -> None:
        if self._initial_slide is not None:
            backend = OpenSlideBackend.from_object(self._initial_slide)
        else:
            backend = OpenSlideBackend(self.path)
        meta = backend.meta
        self._meta = meta
        self.backend = backend
        self.meta = _meta_dict(meta)
        self.minimap_img = self._overview_data_url(backend, meta)
        if self.viewport is None:
            # Headless (no JS view attached): pick the fit viewport — see
            # the ``DEFAULT_PLANNING_WIDTH`` comment (it only sticks headless).
            fit = fit_zoom(meta, *self._default_canvas)
            self.viewport = _vp_dict(
                Viewport(
                    meta.dimensions[0] / 2.0,
                    meta.dimensions[1] / 2.0,
                    fit,
                    *self._default_canvas,
                )
            )
        self.status = (
            f"ready: {meta.dimensions[0]}×{meta.dimensions[1]}, "
            f"{meta.level_count} levels"
        )
        self.slide_open = True
        self._render_once()

    def _overview_data_url(self, backend, meta: SlideMeta, height: int = 180) -> str:
        w, h = meta.dimensions
        mw = max(1, round(height * w / h))
        # get_thumbnail() reads the whole of the level it picks, this one.
        level = level_for_downsample(meta.level_downsamples, max(w / mw, h / height))
        self._check_read_size(
            meta.level_dimensions[level],
            "The slide has no smaller level that suits the minimap: convert it "
            "to a pyramidal image, or pass max_read_pixels=None to open it anyway.",
        )
        return jpeg_data_url(backend.thumbnail((mw, height)))

    def _check_read_size(self, size: tuple[int, int], advice: str) -> None:
        """Raise ``ValueError`` if reading ``size`` exceeds the pixel cap."""
        w, h = size
        cap = self._max_read_pixels
        if cap is not None and w * h > cap:
            raise ValueError(
                f"this would read {w:,} x {h:,} pixels "
                f"({w * h * 4 / 1e6:,.0f} MB); the limit is {cap:,} pixels "
                f"(max_read_pixels). {advice}"
            )

    def close(self) -> None:
        """Close the slide handle and release the widget.

        Idempotent — safe to call multiple times, or after a re-run cell
        created a new widget while this one was still open. Every entry
        point tears down through :meth:`_close_backend` (docs/DESIGN.md
        §5.2), which waits for an in-flight background render.
        """
        self._close_backend()
        super().close()

    def _close_backend(self) -> None:
        """Release the OpenSlide handle — the single teardown path, shared by
        ``close()`` and the comm ``on_close`` handler that frontend disposal
        (clearing a cell output, re-running the cell) routes here.

        Idempotent, and it refuses a render to start. It then waits for a
        render loop that is already running to exit before freeing the
        handle: ``openslide_close()`` requires that no other thread is using
        the object, and closing under an in-flight ``read_region`` aborts
        the kernel process (docs/DESIGN.md §5.2). A loop that outlasts
        ``_TEARDOWN_TIMEOUT`` is reported and the handle is closed anyway —
        a hung vendor read is the only way to reach it.
        """
        with self._render_lock:
            if self._closed:
                return
            self._closed = True
            self.slide_open = False
            rendering = self._rendering_bg
        if rendering and not self._render_done.wait(_TEARDOWN_TIMEOUT):
            warnings.warn(
                "islide: teardown: the render thread is still running after "
                f"{_TEARDOWN_TIMEOUT}s; closing the slide handle anyway",
                UserWarning,
            )
        if self.backend is not None:
            self.backend.close()
            self.backend = None

    # ----------------------------------------------------------- state access
    @property
    def _default_canvas(self) -> tuple[int, int]:
        """Planning canvas size (``DEFAULT_PLANNING_WIDTH`` + the
        ``canvas_h`` trait); headless only — see the ``DEFAULT_PLANNING_WIDTH``
        comment."""
        return (DEFAULT_PLANNING_WIDTH, int(self.canvas_h))

    def _zoom_floor(self, canvas_w: int, canvas_h: int) -> float:
        """Zoom floor of a canvas: its fit zoom divided by ``MIN_ZOOM_PAD`` (the
        pad the JS view uses too). The ceiling is ``_max_zoom``."""
        assert self._meta is not None
        return fit_zoom(self._meta, canvas_w, canvas_h) / MIN_ZOOM_PAD

    @property
    def _min_zoom(self) -> float:
        """Zoom floor: the fit zoom of the current planning canvas
        divided by ``MIN_ZOOM_PAD`` (width: ``canvas_w`` once attached, the headless
        default otherwise; height: the ``canvas_h`` trait). Matches the
        JS ``_zoomBounds`` exactly."""
        vp = self._vp_current
        return self._zoom_floor(vp.canvas_w, vp.canvas_h)

    def _default_viewport(self) -> Viewport:
        """The initial fit-to-slide viewport on the planning canvas."""
        meta = self._meta
        assert meta is not None
        cw, ch = self._default_canvas
        return Viewport(
            meta.dimensions[0] / 2.0,
            meta.dimensions[1] / 2.0,
            fit_zoom(meta, cw, ch),
            canvas_w=cw,
            canvas_h=ch,
        )

    def _validated_viewport(self, raw: Any) -> Viewport | None:
        """The ``viewport`` trait as a ``Viewport``, or ``None`` if it is
        malformed.

        The trait is public and ``sync=True``, so it can arrive from the JS
        view, from a restored notebook state, or from user code
        (``viewer.viewport = {...}``). An unvalidated one reaches planning
        directly and raises there — ``zoom=0`` divides by zero, ``zoom=nan``
        cannot become a tile index, a string center cannot be subtracted —
        so the wire boundary validates here, and clamps zoom into the same
        ``[_min_zoom, _max_zoom]`` range ``_set_viewport_sync`` applies to
        Python-side sets. The center is deliberately *not* clamped: panning
        off-slide is legal on both sides (it just renders empty).
        """
        if not isinstance(raw, dict):
            return None
        cx = _wire_float(raw.get("cx"))
        cy = _wire_float(raw.get("cy"))
        zoom = _wire_float(raw.get("zoom"))
        canvas_w = _wire_pos_int(raw.get("canvas_w"))
        if cx is None or cy is None or zoom is None or canvas_w is None:
            return None
        canvas_h = int(self.canvas_h)
        if self._meta is not None:
            zoom = min(
                max(zoom, self._zoom_floor(canvas_w, canvas_h)), self._max_zoom
            )
        if zoom <= 0.0:
            return None  # degenerate slide/canvas: nothing to plan
        return Viewport(cx, cy, zoom, canvas_w=canvas_w, canvas_h=canvas_h)

    @property
    def _vp_current(self) -> Viewport:
        vp = self.viewport
        if vp is None:
            return self._default_viewport()
        good = self._validated_viewport(vp)
        if good is not None:
            self._vp_last_good = good
            return good
        # Malformed dict: keep the last viewport that made sense rather than
        # raising where only the render thread would see it (the user then
        # sees a stale frame and a traceback in the kernel log). Warned and
        # reported once per bad value — identity, not equality — so a trait
        # stuck on a bad dict says it once, not on every render.
        if vp is not self._vp_last_bad:
            self._vp_last_bad = vp
            warnings.warn(f"islide: ignoring malformed viewport: {vp!r}",
                          UserWarning)
            self.status = "viewport ignored: malformed"
        if self._vp_last_good is not None:
            return self._vp_last_good
        if self._meta is None:
            raise ValueError(f"malformed viewport and no slide open: {vp!r}")
        return self._default_viewport()

    def _on_canvas_h_change(self, change: dict) -> None:
        """Canvas height changed (synced trait): re-render the unchanged
        viewport — the height is not in the wire form (see ``_vp_dict``),
        so a plain render picks it up."""
        if self.viewport is not None:
            self._schedule_render()

    def _on_image_cache_max_change(self, change: dict) -> None:
        """Runtime cap change: re-limit the kernel cache (the JS view
        re-limits its own from the trait). A decrease evicts immediately;
        evicted tiles are re-fetched on the next render. The observer is
        registered after the constructor's initial assignment, so it only
        fires for later (user/wire) changes."""
        self.cache.relimit(int(self.image_cache_max))

    # ------------------------------------------------------ viewport handling
    def _set_viewport_sync(self, vp: Viewport) -> None:
        """Apply a viewport from the Python side and render synchronously."""
        assert self._meta is not None
        zoom = min(max(vp.zoom, self._min_zoom), self._max_zoom)
        vp = vp.with_zoom(zoom)
        self._syncing_viewport = True
        try:
            self.viewport = _vp_dict(vp)
        finally:
            self._syncing_viewport = False
        self._render_once()

    def _on_viewport_change(self, change: dict) -> None:
        # Python-side sets (programmatic API) render inline; JS-originated
        # updates (comm) render on a background thread with coalescing.
        if not self.slide_open or self._syncing_viewport:
            return
        self._schedule_render()

    def _schedule_render(self) -> None:
        with self._render_lock:
            if self._closed:
                # Teardown has started and is waiting for this loop to be
                # idle: a new render must not begin beside that handle.
                return
            if self._rendering_bg:
                self._render_dirty = True
                return
            self._rendering_bg = True
            self._render_done.clear()
        threading.Thread(
            target=self._render_loop, name="islide-render", daemon=True
        ).start()

    def _render_loop(self) -> None:
        try:
            while True:
                try:
                    self._render_once()
                except Exception as exc:
                    # A render failure must not escape the thread (an
                    # unhandled exception there is a traceback in the
                    # kernel log and a silently stale frame) and must not
                    # kill the loop: the traits keep the last good frame,
                    # the status says what happened, and the next viewport
                    # renders normally.
                    warnings.warn(f"islide: render failed: {exc}", UserWarning)
                    self.status = f"render failed: {exc}"
                with self._render_lock:
                    dirty = self._render_dirty
                    self._render_dirty = False
                    if not dirty:
                        # Hand off *under the lock*: a superseding viewport
                        # registered between the last render and this check
                        # must not be lost — clearing the flag outside the
                        # lock would swallow that dirty render.
                        self._rendering_bg = False
                        self._render_done.set()
                        return
        finally:
            with self._render_lock:
                self._rendering_bg = False
            self._render_done.set()

    # --------------------------------------------------------------- rendering
    def _render_once(self) -> ReadPlan | None:
        """Plan + fetch + encode for the current viewport; push to the
        view.

        The plan's chunks are pushed one at a time in the plan's
        viewport-center-first order (docs/DESIGN.md §6.6.2): each chunk
        is read, encoded, and pushed as its own ``tiles``/``tile_geo``
        assignment as soon as its read lands — progressive center-out
        visibility, each tile's crop read exactly once per render, and
        no follow-up push re-sending the center chunk. A single-chunk
        plan pushes once. The JS view accumulates a render's pushes
        (its image cache is a merge, not a replace), so the render's
        final frame is the full viewport while the traits hold only the
        last chunk (last-event semantics).
        """
        if self._closed or not self.slide_open or self._meta is None:
            return None
        vp = self._vp_current
        plan = plan_viewport(self._meta, vp, self.tile_size)
        for chunk in plan.chunks:
            if self._closed:
                # Teardown began mid-render: stop before the next read
                # rather than reading a handle that is being closed (§5.2).
                return plan
            self._push_chunk(
                plan,
                chunk,
                fetch_chunk(
                    self.backend, self.cache, chunk, plan, self._jpeg_quality
                ),
            )
        # Pipeline info only: the live zoom + µm/px belong to the JS
        # readout (which tracks the local transform); repeating them here
        # would show the zoom twice — and this line lags the pointer by
        # the sync debounce anyway. It reports the last completed render.
        self.status = (
            f"level {plan.level}/{self._meta.level_count - 1} · "
            f"{len(plan.tiles)} tiles"
        )
        return plan

    def _push_chunk(
        self,
        plan: ReadPlan,
        chunk: Chunk,
        chunk_tiles: dict[tuple, str],
    ) -> None:
        """Push one chunk's tiles (already-encoded data URLs from
        ``fetch_chunk``) as the ``tiles`` + ``tile_geo`` last-event values
        (the JS view accumulates a render's pushes into its image cache).

        Geometry is absolute level px (``plan.read_origin`` + the tile
        crops) — identical for a tile across a render's pushes, so the
        view can reproject each tile under its own local transform.
        """
        if self._closed:
            # Only reachable past a teardown timeout (§5.2): a disposed
            # widget gets a skipped chunk, not a push into a closing comm.
            return
        geo: dict[str, list[int]] = {}
        urls: dict[str, str] = {}
        rx, ry = plan.read_origin
        for t in chunk.tiles:
            k = f"{t.key[0]}:{t.key[1]}:{t.key[2]}"
            x0, y0, x1, y1 = t.crop
            geo[k] = [t.key[0], rx + x0, ry + y0, x1 - x0, y1 - y0]
            urls[k] = chunk_tiles[t.key]
        self.tiles = urls
        self.tile_geo = geo

    def render(self) -> ReadPlan:
        """Synchronous render of the current viewport (headless/programmatic)."""
        plan = self._render_once()
        assert plan is not None
        return plan

    # --------------------------------------------------------------- public API
    def set_zoom(self, zoom: float, cx: float | None = None, cy: float | None = None) -> Viewport:
        """Set zoom (clamped), optionally moving the view center."""
        z = min(max(float(zoom), self._min_zoom), self._max_zoom)
        vp = self._vp_current.with_zoom(z)
        if cx is not None and cy is not None:
            vp = vp.with_center(cx, cy)
        self._set_viewport_sync(vp)
        return vp

    def center_on(self, cx: float, cy: float) -> Viewport:
        """Move the view center to slide (level-0) coordinates."""
        vp = self._vp_current.with_center(float(cx), float(cy))
        self._set_viewport_sync(vp)
        return vp

    def viewport_bbox(self) -> tuple[float, float, float, float]:
        """Current view in level-0 coordinates, clamped to the slide: (x0, y0, x1, y1)."""
        x0, y0, x1, y1 = self._vp_current.l0_bbox
        w, h = self._meta.dimensions  # type: ignore[union-attr]
        return (max(0.0, x0), max(0.0, y0), min(float(w), x1), min(float(h), y1))

    def read_crop(self, bbox: tuple[float, float, float, float], level: int = 0):
        """Read a region as a PIL image, at level 0 by default.

        ``bbox`` is always in level-0 px. The image has the resolution of
        ``level``, so its size is the bbox's scaled to that level and
        rounded to its pixels. Raises ``ValueError`` above ``max_read_pixels``.
        """
        meta = self._meta
        assert meta is not None
        if not 0 <= level < meta.level_count:
            raise ValueError(f"level must be in 0..{meta.level_count - 1}, got {level!r}")
        x0, y0, x1, y1 = (int(v) for v in bbox)
        w, h = meta.dimensions
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(w, x1), min(h, y1)
        if x1 <= x0 or y1 <= y0:
            raise ValueError(f"empty crop bbox: {bbox}")
        assert self.backend is not None
        # Scale by the level's real size: its downsample is the mean of the two
        # axis ratios, so it can miss the last columns or run past the edge.
        lw, lh = meta.level_dimensions[level]
        lx0, ly0 = min(round(x0 * lw / w), lw - 1), min(round(y0 * lh / h), lh - 1)
        size = (
            max(1, round(x1 * lw / w) - lx0),
            max(1, round(y1 * lh / h) - ly0),
        )
        self._check_read_size(
            size, "Read a smaller region, or a lower-resolution level (level=...)."
        )
        ds = meta.level_downsamples[level]
        # Round down: a read that starts inside a level pixel is blended with
        # what lies past the slide's right and bottom edge.
        return self.backend.read_region((int(lx0 * ds), int(ly0 * ds)), level, size)

    # ------------------------------------------------- read-only annotations
    def set_annotations(self, source: str | Path | dict) -> dict:
        """Import a GeoJSON annotation document (replaces the current set).

        ``source`` is a GeoJSON file path or an already-parsed document
        (dict); its coordinates are level-0 slide px.

        Returns the canonical annotation document (a GeoJSON
        ``FeatureCollection`` in level-0 px of ``{id, geometry,
        properties}`` features), also stored on the synced ``annotations``
        trait; the JS view renders it read-only.
        """
        if isinstance(source, (str, Path)):
            doc: dict = json.loads(Path(source).read_text())
        else:
            doc = source
        parsed = parse_annotations(doc)
        self.annotations = parsed
        return self.annotations

    def clear_annotations(self) -> None:
        """Remove all annotations (the JS overlay clears)."""
        self.annotations = _EMPTY_ANNOTATION_DOC

    # ------------------------------------------------------- overlay (heatmap)
    def set_overlay(
        self,
        source: str | Path | Image.Image,
        alpha: float | None = None,
        transparent: tuple[int, int, int] | None = (0, 0, 0),
    ) -> None:
        """Show a full-slide overlay image over the tiles (e.g. a model
        heatmap PNG rendered at the slide's ``get_thumbnail`` scale).

        ``source`` is a PNG file path or a PIL image. The image is
        stretched over the whole slide, so its aspect ratio must match
        the slide's (a ``get_thumbnail`` output matches up to rounding);
        its alpha channel (or a grayscale/RGB image's content) composites
        with ``overlay_alpha`` opacity — use a heatmap with an alpha
        channel (e.g. matplotlib's default colormap) for transparent
        background. ``alpha`` (0–1) sets the opacity; ``None`` leaves the
        current value. ``transparent``: pixels exactly equal to this RGB
        triple (default: pure black) become fully transparent; pass
        ``None`` to keep the image's own alpha channel untouched.
        Replaces any previous overlay.
        """
        tkey = _validate_transparent_key(transparent)
        img = _load_overlay_image(source)
        _apply_transparency(img, tkey)
        w, h = self._meta.dimensions  # type: ignore[union-attr]
        _check_overlay_aspect(img, w, h)
        self.overlay_img = png_data_url(img)
        if alpha is not None:
            self.overlay_alpha = alpha
        self.status = f"overlay: {img.width}×{img.height} png"

    def clear_overlay(self) -> None:
        """Remove the overlay image (the view draws only tiles again)."""
        self.overlay_img = ""

    # ------------------------------------------------- annotation editing
    def delete_annotation(self, feature_id: str) -> None:
        """Delete the annotation with the given id (the JS view's ``del``
        action, programmatically). Unknown ids are ignored (the status
        reports it)."""
        self.annotation_edit = {"op": "delete", "id": feature_id}

    def set_annotation_label(self, feature_id: str, label: str | None) -> None:
        """Set the label of the annotation with the given id. ``None``,
        ``""`` and whitespace-only clear it (no label)."""
        self.annotation_edit = {
            "op": "set_label", "id": feature_id, "label": label,
        }

    def set_annotation_color(
        self, feature_id: str, color: str | None = None, fill: str | None = None
    ) -> None:
        """Set the stroke color and/or fill of the annotation with the given
        id (CSS color strings; ``None`` = the default: black stroke,
        transparent fill)."""
        self.annotation_edit = {
            "op": "set_color", "id": feature_id, "color": color, "fill": fill,
        }

    def set_annotation_vertex(
        self, feature_id: str, index: int, x: float, y: float
    ) -> None:
        """Move one position of the annotation with the given id
        (docs/annotations.md) — the same edit a vertex drag in the view
        issues: the
        position at flat ``index`` in the feature's canonical position
        order (a Point's single position; a MultiPoint's / LineString's
        positions; a Polygon's rings in order — outer first, then holes,
        positions within a ring; a MultiPolygon's islands in order, rings
        within an island, positions within a ring) goes to level-0 px
        ``(x, y)``. An id that does not address a feature of the current
        set is ignored (the status reports it); an out-of-range ``index``
        or a move that would degenerate the geometry is refused (the set
        is unchanged)."""
        self.annotation_edit = {
            "op": "set_vertex", "id": feature_id,
            "index": int(index), "x": float(x), "y": float(y),
        }

    def add_annotation_vertex(
        self, feature_id: str, index: int, x: float, y: float
    ) -> None:
        """Add one position to the annotation with the given id
        (docs/annotations.md) — the same edit a click on the selected
        feature's edge in the view issues: a position of level-0 px
        ``(x, y)`` is inserted at flat ``index`` in the feature's
        canonical segment order (a LineString's ``n`` positions give
        ``n - 1`` segments; a Polygon ring of ``n`` positions gives ``n``
        segments — the last being the closing edge back to the ring's
        first position; a Polygon's rings in order, a MultiPolygon's
        islands in order, rings within an island). An id that does not
        address a feature of the current set is ignored (the status
        reports it); an out-of-range ``index``, a position on top of an
        existing vertex, or an insertion that would degenerate the
        geometry is refused (the set is unchanged)."""
        self.annotation_edit = {
            "op": "add_vertex", "id": feature_id,
            "index": int(index), "x": float(x), "y": float(y),
        }

    # --------------------------------------- drawn polygons (JS -> Py)
    # (the edit-command observer is registered with this one above;
    # both apply to `annotations` and push the updated set)
    def _on_last_polygon_change(self, change: dict) -> None:
        """A drawn polygon ring arrived from the view (docs/DESIGN.md §6.4).

        Normalize with the shared ring helper (the same code path imported
        GeoJSON rings use), then either append a polygon feature to
        ``annotations`` — fresh non-colliding id, empty properties — or
        discard: warn + status, no state change. Either way the
        ``last_polygon`` trait itself is untouched: it is a last-event
        slot, not a collection, and assigning the *updated* document
        syncs the result back down.
        """
        ring = change["new"]
        if ring is None:
            return
        norm = normalize_ring(ring)
        if norm is None:
            warnings.warn(
                "islide: discarding drawn polygon "
                "(needs >= 3 non-collinear finite points)",
                UserWarning,
            )
            self.status = "Discarded: polygon needs ≥ 3 non-collinear points"
            return
        fid = self._next_annotation_id()
        doc = self.annotations
        self.annotations = {
            "type": "FeatureCollection",
            "features": [
                *doc["features"],
                {
                    "type": "Feature",
                    "id": fid,
                    "geometry": {"type": "Polygon", "coordinates": [norm]},
                    "properties": {},
                },
            ],
        }
        self.status = f"Added polygon #{fid}"

    def _next_annotation_id(self) -> str:
        """A fresh ``aN`` id that collides with no current feature id."""
        used = {f.get("id") for f in self.annotations.get("features", [])}
        n = 0
        while f"a{n}" in used:
            n += 1
        return f"a{n}"

    # ----------------------------------- annotation editing (JS -> Py)
    def _on_annotation_edit_change(self, change: dict) -> None:
        """A view edit command arrived (docs/DESIGN.md §6.5): apply it to
        ``annotations`` (pure ``apply_edit``) and push the updated set.

        A malformed command (warned) or an id that no longer addresses a
        feature (a Python-side ``set_annotations()`` replace can race a JS
        click) leaves the document untouched; the status reports the
        ignored edit either way. The ``annotation_edit`` trait itself is
        the last-event slot and is not cleared: it carries the last
        issued command (a re-attached view applies it to its own state;
        the observer does not re-apply it).
        """
        cmd = change["new"]
        if cmd is None:
            return
        try:
            doc = apply_edit(self.annotations, cmd)
        except ValueError as e:
            # A malformed wire payload, or a vertex move / insert Python
            # refused (bad index, non-finite position, a coincident
            # vertex, or the edit would degenerate the geometry) — warn,
            # keep state, and say so.
            warnings.warn(f"islide: ignoring annotation edit: {e}", UserWarning)
            self.status = f"edit ignored: {e}"
            return
        if doc is None:
            self.status = "edit ignored: unknown annotation id"
            return
        self.annotations = doc
        fid = cmd["id"]
        if cmd["op"] == "delete":
            self.status = f"deleted #{fid}"
        else:
            what = {
                "set_label": "label",
                "set_color": "color",
                "set_vertex": "vertex",
                "add_vertex": "vertex",
            }[cmd["op"]]
            self.status = f"edited #{fid} ({what})"

    # ------------------------------------------------------------ resync
    def _on_resync_change(self, change: dict) -> None:
        """A JS view attached (or re-attached): re-render so it receives
        the full set — its image-cache seed is only the last chunk (full
        rationale in the ``resync`` trait comment)."""
        self._schedule_render()
