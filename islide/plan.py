"""Viewport -> read plan. Pure math over :class:`SlideMeta`; no I/O.

Coordinate models (verified against libopenslide, see docs/DESIGN.md §8):

* ``read_region(location=loc_l0, level=L, size=(w, h))`` returns an image of
  exactly ``(w, h)`` (out-of-bounds areas filled by the vendor, e.g.
  transparent black), whose top-left pixel is the level-L pixel
  ``floor(loc_l0 / ds[L])`` (per axis).
* Consequence: ``loc_l0 = ceil(P * ds[L])`` anchors the read at exactly
  level pixel ``P`` (for ``ds >= 1``; see ``test_plan.py``).

The plan's tiles are additionally grouped into chunks (docs/DESIGN.md
§6.6) — grid-anchored 4x4-cell (1024-px at the default cell) blocks,
center-first by distance from the viewport center. Each chunk's tiles are
served by one covering read of their union; the widget pushes the chunks
one at a time in that order
(per-chunk push, docs/DESIGN.md §6.6.2).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .viewport import SlideMeta, Viewport


@dataclass(frozen=True)
class Tile:
    """One display tile from the read plan.

    ``key`` is the cache-stable grid cell; ``crop`` is the part of that cell
    the read image actually contains, relative to
    :attr:`ReadPlan.read_origin`. These are the plan's only coordinates: the
    wire sends level-px geometry (``tile_geo``) and the view projects it to
    screen px itself (``tilemath.tileScreenRect``), so the plan carries no
    screen-space math.
    """

    key: tuple[int, int, int]  # (level, tx, ty); grid cells of ``tile_size`` level px
    crop: tuple[int, int, int, int]  # box (x0, y0, x1, y1) inside the read image


@dataclass(frozen=True)
class Chunk:
    """One center-first fetch block: the plan's tiles that fall in one
    grid-anchored 4x4-tile-cell block of the plan's level (docs/DESIGN.md
    §6.6), served by one covering read of the tiles' union (fetch layer).

    ``size`` is the clamped block rect in level-px (used for the
    center-first ordering); ``read_origin`` is the block's top-left in
    level px, clamped to the level origin (negative edge blocks) and
    anchored to the global tile grid (the block's far edge is fitted by
    ``size``); ``tiles`` carry crops relative to :class:`ReadPlan.read_origin`
    as always (the fetch layer converts them to the chunk read).
    """

    size: tuple[int, int]  # clamped block size in level px (ordering)
    read_origin: tuple[int, int]  # level px of the block read's top-left
    tiles: tuple[Tile, ...]


@dataclass(frozen=True)
class ReadPlan:
    """How to satisfy a viewport: chunked region reads, sliced into tiles.

    ``read_origin`` is the top-left of the *union* read rect (the grid
    cells covering the viewport, clamped to the level) in level px; tile
    crops are relative to it. ``chunks`` splits the same tiles into
    grid-anchored 1024-px blocks, center-first — the widget pushes the
    chunks one at a time in that order (docs/DESIGN.md §6.6.2). A
    viewport small enough for one block is a single-chunk plan.
    """

    level: int
    downsample: float
    read_origin: tuple[int, int]  # level px of the union read rect's top-left
    tiles: tuple[Tile, ...]
    chunks: tuple[Chunk, ...]


def level_for_downsample(level_downsamples: tuple[float, ...], need: float) -> int:
    """OpenSlide's ``get_best_level_for_downsample``: the last level with
    ``ds <= need``, or level 0."""
    L = 0
    for i, ds in enumerate(level_downsamples):
        if ds <= need:
            L = i
    return L


def select_level(level_downsamples: tuple[float, ...], zoom: float) -> int:
    """Coarsest pyramid level that is still at least as detailed as the screen.

    Picks the largest ``L`` with ``downsample[L] <= 1/zoom``, i.e. the last
    level whose own resolution still matches or beats the screen. A level
    pixel then covers at most one screen pixel (``ds * zoom <= 1``), so a
    tile draw only ever down-scales; the leftover factor ``1 / (ds * zoom)``,
    always below one pyramid step, is what the canvas shrinks. That is the
    sharp choice; the price is on the read side (see below).

    This *is* OpenSlide's own rule: it is exactly
    ``slide.get_best_level_for_downsample(1/zoom)`` — libopenslide returns
    the last level with ``ds <= requested`` — the selector
    ``get_thumbnail`` and ``deepzoom`` build on (``get_thumbnail`` applies
    the same leftover factor as one LANCZOS shrink instead of a canvas
    resample). ``tests/test_integration.py`` pins the two against each other
    on a real slide.

    Two costs follow from it, both documented in docs/DESIGN.md §4:

    * When the zoom asks for more detail than level 0 holds (``zoom > 1``),
      no level qualifies and the fallback is level 0 — the only up-scale
      this rule leaves, and the only one OpenSlide's rule cannot avoid.
    * When a pyramid step is coarser than the screen needs (Aperio/Ventana
      and Hamamatsu step by 4x), the worst zoom in such a gap reads a full
      step finer — up to ``step**2`` times the pixels/tiles of a matched
      level.

    ``zoom`` arrives finite and positive (both sides clamp it:
    ``_set_viewport_sync``/``_zoom_floor`` here, ``_zoomBounds`` in the JS
    view), so ``need`` is never infinite; an empty level table gives 0.
    """
    return level_for_downsample(level_downsamples, 1.0 / zoom)


def anchor_l0(p: int, ds: float) -> int:
    """Level-0 location that anchors ``read_region`` at level pixel ``p``.

    ``floor(anchor_l0(p, ds) / ds) == p`` for all ``ds >= 1``.
    """
    return int(math.ceil(p * ds))


def _chunk_tiles(
    meta: SlideMeta,
    level: int,
    ds: float,
    vp: Viewport,
    tiles: list[Tile],
    t: int,
) -> tuple[Chunk, ...]:
    """Group the plan's tiles into chunks (docs/DESIGN.md §6.6).

    A tile belongs to the grid-anchored block of its cell
    (``tx // 4``, ``ty // 4`` — a 4x4-cell, 1024-px at the default cell
    size, anchored to the global tile grid; floor grouping, so edge
    blocks may be negative). Each block is one chunk, served by one
    covering read of its tiles' union (the fetch layer); the chunks are
    ordered by squared distance from the viewport center to the block
    center
    (center-first; ties keep the tile iteration order, so the order is
    deterministic).
    """
    block = 4 * t
    lw, lh = meta.level_dimensions[level]
    blocks: dict[tuple[int, int], list[Tile]] = {}
    for tile in tiles:
        b = (tile.key[1] // 4, tile.key[2] // 4)
        blocks.setdefault(b, []).append(tile)

    chunks: list[Chunk] = []
    for (bx, by), block_tiles in blocks.items():
        ox = max(0, bx * block)
        oy = max(0, by * block)
        chunks.append(
            Chunk(
                size=(min(block, lw - ox), min(block, lh - oy)),
                read_origin=(ox, oy),
                tiles=tuple(block_tiles),
            )
        )
    chunks.sort(
        key=lambda c: (
            (c.read_origin[0] + c.size[0] / 2.0) * ds - vp.cx
        )
        ** 2
        + ((c.read_origin[1] + c.size[1] / 2.0) * ds - vp.cy) ** 2
    )
    return tuple(chunks)


def plan_viewport(
    meta: SlideMeta,
    vp: Viewport,
    tile_size: int = 256,
) -> ReadPlan:
    """Compute the read plan for a viewport.

    The level covering the viewport is clamped to the level bounds and
    sliced into a ``tile_size`` grid. The tile grid is
    global (aligned to 0 at every zoom), so tiles are cache-stable across
    pan/zoom. The tiles are also grouped into chunks (grid-anchored 4x4-cell
    blocks, center-first; docs/DESIGN.md §6.6) — each chunk is
    one ``read_region``; the widget pushes the chunks one at a time in
    center-first order, each chunk after its own read lands.
    """
    level = select_level(meta.level_downsamples, vp.zoom)
    ds = meta.level_downsamples[level]
    lw, lh = meta.level_dimensions[level]
    x0, y0, x1, y1 = vp.l0_bbox  # level-0 floats

    # Viewport in level px (floats).
    lx0, ly0, lx1, ly1 = x0 / ds, y0 / ds, x1 / ds, y1 / ds

    # Grid cells overlapping the viewport (grid is global: cell (tx, ty)
    # covers level px [tx*T, (tx+1)*T) x [ty*T, (ty+1)*T)).
    t = tile_size
    tx0 = math.floor(lx0 / t)
    tx1 = math.ceil(lx1 / t) - 1
    ty0 = math.floor(ly0 / t)
    ty1 = math.ceil(ly1 / t) - 1
    if tx1 < tx0 or ty1 < ty0:
        return ReadPlan(level, ds, (0, 0), (), ())

    # Read rectangle = union of those cells, clamped to the level bounds.
    # Anchoring the read rect to the tile grid means each tile's crop
    # depends only on the cell and the slide boundary — never on the
    # viewport — so the (level, tx, ty) cache key is sound (a non-anchored
    # rect cuts cells at its edges and the cached partial crop gets served
    # stretched as a full cell later).
    rx = max(0, tx0 * t)
    ry = max(0, ty0 * t)
    rx1 = min(lw, (tx1 + 1) * t)
    ry1 = min(lh, (ty1 + 1) * t)
    if rx1 <= rx or ry1 <= ry:
        # Viewport entirely off-slide: nothing to read or draw.
        return ReadPlan(level, ds, (0, 0), (), ())

    tiles: list[Tile] = []
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            c0x = max(tx * t, rx)
            c0y = max(ty * t, ry)
            c1x = min(tx * t + t, rx1)
            c1y = min(ty * t + t, ry1)
            if c1x <= c0x or c1y <= c0y:
                continue  # outside the read rect (off-slide)
            tiles.append(
                Tile(
                    key=(level, tx, ty),
                    crop=(c0x - rx, c0y - ry, c1x - rx, c1y - ry),
                )
            )

    return ReadPlan(
        level, ds, (rx, ry), tuple(tiles),
        _chunk_tiles(meta, level, ds, vp, tiles, t),
    )
