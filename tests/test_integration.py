"""Integration tests against the real test slide (needs openslide +
data/CMU-1.tiff, downloaded at test time when missing -- see conftest.py)."""
import base64
import io

import pytest
from PIL import Image

try:
    import openslide  # noqa: F401
    HAS_OPENSLLIDE = True
except ImportError:
    HAS_OPENSLLIDE = False

from islide.backend import OpenSlideBackend
from islide.cache import TileCache
from islide.fetch import fetch_chunk
from islide.plan import anchor_l0, plan_viewport, select_level
from islide.viewport import Viewport, fit_zoom

from util import SLIDE_PATH, screen_covered, tile_level_rect

SLIDE = str(SLIDE_PATH)

pytestmark = [
    pytest.mark.skipif(not HAS_OPENSLLIDE, reason="openslide-python not installed"),
]


def _decode_data_url(url: str) -> "Image.Image":
    _, b64 = url.split(",", 1)
    return Image.open(io.BytesIO(base64.b64decode(b64)))


def _mae(a: "Image.Image", b: "Image.Image") -> float:
    """Mean absolute per-channel error (0–255) between two same-size images."""
    ta = a.convert("RGB").tobytes()
    tb = b.convert("RGB").tobytes()
    assert len(ta) == len(tb)
    return sum(abs(x - y) for x, y in zip(ta, tb)) / len(ta)


class CountingBackend:
    def __init__(self, inner):
        self.inner = inner
        self.reads = 0

    def read_region(self, loc, level, size):
        self.reads += 1
        return self.inner.read_region(loc, level, size)


@pytest.fixture(scope="module")
def backend(slide_path):
    b = OpenSlideBackend(slide_path)
    yield b
    b.close()


def test_meta(backend):
    m = backend.meta
    assert m.dimensions == (46000, 32914)
    assert m.level_count == 9
    assert m.level_downsamples[0] == 1.0
    assert m.level_downsamples == tuple(sorted(m.level_downsamples))
    assert m.mpp == 1000


def test_select_level_matches_openslide(backend):
    """§4: the level selector *is* OpenSlide's rule, checked on a real pyramid.

    ``select_level(dss, zoom)`` must equal
    ``slide.get_best_level_for_downsample(1/zoom)`` — the selector
    ``get_thumbnail`` and ``openslide.deepzoom`` build on — across the zoom
    range the viewer can reach (the fit floor through the 16x ceiling), and
    therefore at both fallbacks: a zoom past level 0's resolution (level 0,
    the only level there is) and a zoom below the pyramid's range (the
    coarsest level). The second half is the point of the rule: the chosen
    level is at or finer than the screen, so the canvas shrinks each tile
    (``ds * zoom <= 1``) instead of stretching it — the blurry case.
    """
    import openslide

    dss = backend.meta.level_downsamples
    fit = fit_zoom(backend.meta, 960, 540)
    ladder = [fit / 4, fit, fit * 2, 0.007, 0.02, 0.05, 0.1, 0.2, 0.3,
              0.4, 0.5, 0.6, 0.7, 0.9, 1.0, 2.0, 4.0, 8.0, 16.0]
    with openslide.OpenSlide(SLIDE) as osr:
        for zoom in ladder:
            level = select_level(dss, zoom)
            assert level == osr.get_best_level_for_downsample(1.0 / zoom), zoom
            if level > 0:  # level 0 at zoom > 1 is the up-scale with no alternative
                assert dss[level] * zoom <= 1.0, (zoom, level, dss[level])


def test_render_roundtrip(backend):
    cache = TileCache()
    cb = CountingBackend(backend)
    W, H = backend.meta.dimensions
    vp = Viewport(cx=W / 2, cy=H / 2, zoom=0.007, canvas_w=960, canvas_h=540)
    plan = plan_viewport(backend.meta, vp, 256)
    assert plan.tiles
    tiles: dict = {}
    for chunk in plan.chunks:
        tiles.update(fetch_chunk(cb, cache, chunk, plan))
    # One covering read per chunk (all tiles cold). At the fit zoom of a 2x
    # pyramid the whole slide lands in one 1024 px block; cells entirely off
    # the level are pruned, so a fit viewport is one chunk even though its
    # grid reaches past the level edge.
    assert cb.reads == len(plan.chunks)
    lw, lh = backend.meta.level_dimensions[plan.level]
    biggest = 0
    for t in plan.tiles:
        _, tx, ty = t.key
        url = tiles[t.key]
        assert url.startswith("data:image/jpeg;base64,")
        # The decoded tile is exactly its grid cell clipped to the level: a
        # full 256 px cell in the middle of the slide, a sliver at the edge
        # (the fit-zoom grid always reaches one).
        assert _decode_data_url(url).size == (
            min(tx * 256 + 256, lw) - tx * 256,
            min(ty * 256 + 256, lh) - ty * 256,
        )
        biggest = max(biggest, len(url))
    assert biggest > 1000  # a full cell is real image content, not a stub


def test_cache_warm_second_fetch_no_reads(backend):
    cache = TileCache()
    cb = CountingBackend(backend)
    W, H = backend.meta.dimensions
    vp = Viewport(cx=W / 2, cy=H / 2, zoom=1.0, canvas_w=960, canvas_h=540)
    plan = plan_viewport(backend.meta, vp, 256)
    assert plan.level == 0  # zoom 1.0 -> level 0
    for chunk in plan.chunks:
        fetch_chunk(cb, cache, chunk, plan)
    n = cb.reads
    assert n >= 1
    for chunk in plan.chunks:
        fetch_chunk(cb, cache, chunk, plan)  # everything from cache now
    assert cb.reads == n


def test_off_slide(backend):
    vp = Viewport(cx=10**7, cy=10**7, zoom=0.5)
    plan = plan_viewport(backend.meta, vp, 256)
    assert plan.tiles == ()


def test_corner_viewport(backend):
    vp = Viewport(cx=0, cy=0, zoom=0.25)
    plan = plan_viewport(backend.meta, vp, 256)
    assert plan.tiles
    # every crop is clamped to the level, so nothing off-slide is drawn
    lw, lh = backend.meta.level_dimensions[plan.level]
    assert all(0 <= x0 < x1 <= lw and 0 <= y0 < y1 <= lh
               for x0, y0, x1, y1 in (tile_level_rect(plan, t) for t in plan.tiles))
    # the in-slide corner of the canvas is covered, off-slide is not
    # (canvas is 960x540, zoom 0.25 -> on-slide region is sx in [480, 960)
    # and sy in [270, 540))
    assert screen_covered(plan, vp, 700, 500)
    assert not screen_covered(plan, vp, 100, 100)


def test_tile_cache_is_viewport_invariant(backend):
    """A tile's image must depend only on (level, tx, ty) and the slide bounds,
    never on which viewport fetched it. (Previously the read rect's edges cut
    through cells, so a tile cached as a partial crop at one viewport's edge
    was later served stretched as a full cell.)

    The cache stores the *encoded* tile (JPEG data URL), so the content
    check decodes it and compares against the slide's exact pixels with a
    small tolerance (JPEG is lossy; a wrong region would differ by orders
    of magnitude). The size check stays exact — decoding recovers the
    crop's dimensions exactly."""
    T = 256
    cache = TileCache()
    ds0 = backend.meta.level_downsamples[0]
    W, H = backend.meta.dimensions
    for dx, dy in ((0, 0), (150, 0), (0, 150), (400, 0), (0, 900), (-300, 0)):
        vp = Viewport(cx=8192 + dx, cy=8192 + dy, zoom=16.0, canvas_w=300, canvas_h=300)
        plan = plan_viewport(backend.meta, vp, T)
        assert plan.level == 0
        for chunk in plan.chunks:
            fetch_chunk(backend, cache, chunk, plan)
        for t in plan.tiles:
            _, tx, ty = t.key
            img = _decode_data_url(cache.get(t.key))
            cw = min(tx * T + T, W) - tx * T
            ch = min(ty * T + T, H) - ty * T
            assert img.size == (cw, ch)
            # content must be the slide pixels for that cell (lossy tolerance)
            truth = backend.read_region(
                (anchor_l0(tx * T, ds0), anchor_l0(ty * T, ds0)), 0, (T, T)
            )
            lx0 = t.crop[0] + plan.read_origin[0] - tx * T
            ly0 = t.crop[1] + plan.read_origin[1] - ty * T
            crop = truth.crop((lx0, ly0, lx0 + cw, ly0 + ch))
            assert _mae(img, crop) <= 4
