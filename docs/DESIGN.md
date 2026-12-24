# jupyter-islide — Design Document

An [ipywidgets](https://ipywidgets.readthedocs.io/)-based widget for
interactively exploring pathology whole-slide images (WSIs) in Jupyter,
backed by [OpenSlide](https://openslide.org/) via
[openslide-python](https://github.com/openslide/openslide-python).

This document describes the system as it is. [index.md](index.md) is the reader map; the
deep dives live alongside it: the annotation document model, drawing, and editing
([annotations.md](annotations.md)); the test suites
([testing.md](testing.md)); packaging, dependencies, and release
([packaging.md](packaging.md)); verified OpenSlide API notes
([openslide-api.md](openslide-api.md)).

**The § numbers in this file are load-bearing.** Comments across `islide/`, `frontend/`, and
`tests/` cite them by number (`docs/DESIGN.md §6.6.2` and friends), so keep the numbering
stable: extend a range or add a new subsection at its end rather than renumbering.

---

## 1. Problem

Whole-slide images are enormous (typically 100k × 100k px, several GB) and
are customarily viewed in dedicated desktop apps (OpenSlide viewer, Aperio,
etc.). Researchers working in Jupyter have no convenient way to:

- open a WSI next to their data,
- zoom into a region of interest (ROI) and inspect it interactively,
- navigate programmatically (e.g. "jump to the bounding box computed by my
  segmentation"),
- correlate image regions with annotations.

Existing Python options are either static (dump a full image or a pre-cut
crop) or heavyweight (standalone viewers, remote servers like
`openslide_server`, DeepZoom tileservers).

**Goal:** a `SlideViewer` widget: open a file, pan/zoom it in the
notebook, drive it from Python.

## 2. Goals / Non-goals

### Goals

- Open any slide format supported by OpenSlide (Aperio SVS, MIRAX,
  Hamamatsu, Leica, Ventana, generic tiled TIFF, …).
- Smooth interactive pan/zoom with the mouse (scroll = zoom at cursor,
  drag = pan), a minimap for coarse navigation, and a level cross-fade so
  zooming across a level boundary stays smooth (§6.6).
- Programmatic control: `center_on(x, y)`, `set_zoom(z)`, viewport queries,
  `read_crop`.
- Annotation overlay: import shapes from GeoJSON, hand-draw polygons, and
  select / delete / label / recolor / vertex-edit them in the view
  ([annotations.md](annotations.md)).
- Full-slide overlay image with adjustable opacity (e.g. a model heatmap
  over the H&E stain).
- Stay in the kernel: no external server, no tile pyramid to pre-generate.

### Non-goals

- Full geometry editing of annotations: the view can drag an individual
  vertex and insert one into a selected feature's edge, but there is no
  per-shape move, resize, or bulk geometry edit — and no multi-select,
  undo/redo, export, or hover tooltips.
- Remote slides (HTTP/`openslide_server`, S3). *The backend interface is
  designed to allow it later (§7.1); the shipped viewer is local files
  only.*
- JupyterLite (OpenSlide is a C library; no WASM build to maintain).
- Multi-slide side-by-side comparison (the API allows it; UI doesn't).
- Serving slides to other people (this is a personal/research viewer, not a
  web service).
- Associated images (e.g. Aperio whole-slide macro shots in
  `slide.associated_images`) — a candidate future "overview" source; not
  exposed.

## 3. Architecture Overview

```
┌────────────────────────────────────────────────────────────┐
│  Jupyter frontend (classic notebook or JupyterLab)         │
│                                                            │
│  ┌──────────────────────────────────────────────────────┐  │
│  │  jupyter-islide JS view (small @jupyter-widgets view)│  │
│  │                                                      │  │
│  │  canvas.islide-canvas        canvas.islide-annotations│  │
│  │  (tile + overlay composit)   (shapes in slide coords)│  │
│  │  canvas.minimap              toolbar (buttons, mpp   │  │
│  │                              readout, α slider)      │  │
│  │                                                      │  │
│  │  mouse/keyboard: wheel, drag, A, Esc ──► traits     │  │
│  └───────────────────────▲──────────────────────────────┘  │
│                          │ comm (ipywidgets traits)
└──────────────────────────┼──────────────────────────────────┘
                           │  viewport: {cx, cy, zoom, …}
                           │  tiles:    {key: b64-jpeg}   (Py ─► JS only)
                           │  annotations: {FC}           (Py ─► JS;
                           │                                   edits return
                           │                                   as commands)
┌──────────────────────────┴──────────────────────────────────┐
│  Kernel (Python)                                            │
│                                                             │
│  SlideViewer (widgets.DOMWidget)                            │
│    ├─ SlideBackend ── openslide.OpenSlide                  │
│    │    ├─ metadata (levels, ds factors, mpp, thumbnail)   │
│    │    └─ read_region() ─► PIL.Image (RGBA)               │
│    ├─ plan  (viewport ─► grid-anchored, center-first reads)│
│    ├─ fetch (chunks ─► cache ─► one read per chunk, crop)  │
│    ├─ TileCache   (LRU, count-budgeted, encoded tiles)      │
│    └─ state: SlideMeta, Viewport, annotation document      │
└─────────────────────────────────────────────────────────────┘
```

Design rule: **the Python side owns all state and all decoding.** The JS
view is a dumb compositor: it renders whatever tiles it's given, at the
positions the Python side computes, and reports pointer input. This keeps
the notebook kernel the single source of truth, makes programmatic control
trivial, and keeps the JS tiny.

## 4. Coordinates

- **Slide coordinates** are canonical: integer pixels at level 0 (full
  resolution), origin top-left, y down. All public API, callbacks, and
  annotations use these.
- **Viewport** = `(cx, cy, zoom)` where `(cx, cy)` is the slide-coordinate
  center of the canvas and `zoom` = screen pixels per level-0 pixel.
  - `zoom = 1` ⇒ 1:1 with full resolution.
  - Microscope magnification and µm/px are derived:
    `mpp_screen = mpp_level0 / zoom` (mpp from the `openslide.mpp-x`
    property); the JS readout shows both (`"2× · 500 µm/px"`).
- **Level selection:** for the current zoom pick the *coarsest* pyramid
  level L with `downsample[L] <= 1/zoom` (the **largest** such `ds`; level 0
  as the fallback when the zoom asks for more detail than level 0 holds).
  A level pixel then covers at most one screen pixel (`ds·zoom ≤ 1`), so a
  tile draw only ever **down**-scales — the sharp choice — and the leftover
  factor `1/(ds·zoom)`, always under one pyramid step, is what the canvas
  shrinks.

  This is OpenSlide's own rule: exactly
  `slide.get_best_level_for_downsample(1/zoom)` — libopenslide returns the
  **last** level with `ds ≤ requested` — the selector `get_thumbnail` and
  `deepzoom` build on, with `get_thumbnail` applying that same leftover
  factor as one LANCZOS shrink where we let the canvas do it (§5 step 4).
  The method's documented weakness — it "can up-scale" — is only its
  `requested < 1` branch (more detail than level 0 has), where it returns
  level 0 because nothing finer exists; the middle of the pyramid is exactly
  where the `≤` rule is sharp. `select_level` is checked against
  `get_best_level_for_downsample` on a real pyramid in
  `tests/test_integration.py::test_select_level_matches_openslide`; see
  [openslide-api.md](openslide-api.md).

  Two costs follow, accepted deliberately: **reads** — a pyramid that steps
  more coarsely than the screen needs (Aperio/Ventana/Hamamatsu step 4×;
  TCGA SVS files are usually `[1, 4, 16, 64]`) reads a full step finer in
  the worst zoom of such a gap, up to `step²` the pixels/tiles (§9 note);
  and **HiDPI** — `zoom` is CSS px (§6.2) and no `dpr` crosses the wire, so
  selection is CSS-space and a 2× display ends up drawing its sharpest
  levels 1–2× upscaled in *device* px (level 0 is all there is beyond
  `zoom = 1`).

## 5. Rendering Pipeline

Per viewport change (coalesced to at most one in-flight pass):

1. **Plan.** Viewport in slide coords → screen rect → the covering grid
   cells at level L (global 256-px grid; cell `(tx, ty)` covers level px
   `[tx·T, (tx+1)·T) × [ty·T, (ty+1)·T)`). The **read rectangle is the
   union of those cells, clamped to the level bounds** — anchored to the
   tile grid, *not* to the viewport edges. This invariant is what makes
   the `(level, tx, ty)` cache key sound: a tile's crop then depends only
   on the cell and the slide boundary, never on the viewport (a
   viewport-anchored rect cuts cells at its edges; the cached partial crop
   is later served stretched as a full cell — the bug this avoids,
   regression-tested in
   `tests/test_integration.py::test_tile_cache_is_viewport_invariant`).
2. **Fetch.** Chunks of the grid (4×4-tile blocks, viewport-center first —
   §6.6.2), one `read_region(location, level=L, size=rect_L.size)` call
   per chunk with any missing tile (see §5.1) — the read rect is the union
   of that chunk's missing tiles' cells — then crop the result into display
   tiles in Python with PIL. The tile cache is checked per tile; only
   uncached cells are read.
3. **Encode.** Each tile → JPEG (quality 85 default,
   `jpeg_quality=1..95` constructor argument) → base64 in the `tiles`
   trait: `{ "<L>:<tx>:<ty>": "data:image/jpeg;base64,…" }`.
4. **Draw.** The JS view composites tiles into `canvas.islide-canvas` at
   `screen_pos = (tile_pos_in_slide / zoom)`. The selected level is at or
   finer than the screen (§4), so that draw is a *shrink* — by up to one
   pyramid step — except at level 0 with `zoom > 1`, where nothing finer
   exists; `imageSmoothingQuality = 'high'` is set on the context so the
   shrink is filtered, since the default (plain bilinear, no prefilter)
   aliases past ~2×. Then the full-slide overlay image (if set) and, on
   the second canvas, the annotations. The canvas background is a
   gray/white checkerboard (transparency-checkerboard style, an 8-px
   check), painted as a repeating pattern fill before the tiles; over
   the slide's screen rect it is covered by a whole-slide low-res
   underlay — the minimap overview image stretched over the slide — so
   an area inside the slide without a loaded tile yet (a pan ahead of
   the next render pass) shows a blurry preview of the region, while
   the checkerboard is left beyond the slide bounds. Out-of-bounds
   reads are clamped, never requested.

### 5.1 Fetch strategy: "one big read, crop in Python"

`read_region` is an OpenSlide decode call; calling it per 256 px tile
(≈ 50+ calls per screen at moderate zoom) is dominated by decode setup,
not pixels. Instead, per chunk we read the *covering rectangle of the
chunk's missing cells* in a single call and slice it into tiles: a cold
chunk reads the union of its cells (≤ one 1024-px block — on the order of
a canvas quadrant at the selected level), and a partially missed chunk
(LRU eviction, level switch) reads only the cells it lost — a single
evicted tile costs one 256-px read, not a block. Consequences:

- a few decode calls per viewport instead of ~50;
- the tile cache still makes re-visits of panned-to regions free;
- no per-tile thread pool (a single in-flight fetch pass is enough).

### 5.2 Caching

- **TileCache**: LRU keyed by `(level, tx, ty)`, valued by the encoded
  tile data URL (JPEG — much smaller than the decoded `tile_size²·4`
  cell it stands in for, and a hit is re-used without re-encoding).
  Budgeted by tile *count* (`image_cache_max`, default 1000). Same cap
  and key scheme as the JS view's decoded-image cache: one user
  setting, both sides. Key validity rests on the
  grid-anchored read rect (§5, step 1): the cached tile for a cell is
  always exactly `cell ∩ slide bounds`, at every zoom and viewport.
- **Slide handle**: `OpenSlide` objects are opened synchronously in the
  widget constructor (opening large SVS files can take seconds; the
  constructor blocks until open, and raises on failure) and kept open while
  the viewer is live. Both disposal paths — `close()`, and the comm
  `on_close` handler registered in the constructor for frontend disposal
  without `close()` (ipywidgets 8 has no Python-side dispose hook, and a
  kernel-side `close()` does not fire the comm's `on_close`) — go through
  one teardown path: it sets the closed flag (so no render can start),
  waits for a render loop already running to exit, then frees the handle.
  The wait is required, not polite: `openslide_close()` states no other
  thread may be using the object, and closing beside an in-flight
  `read_region` aborts the kernel process (`read_region` is a ctypes call
  that releases the GIL, so the two really do run beside each other). A
  render that outlasts the 10 s wait is reported and the handle is closed
  anyway; a render already past its entry check skips its remaining chunks
  rather than starting a new read.
- **Minimap image** and slide **metadata** computed once at open.

### 5.3 Encoding choice

- JPEG q≈85 for tiles: 10–40 KB/tile over the comm; visually lossless for
  tissue at display size. Quality is a widget constructor argument
  (`jpeg_quality=85` default); there is no PNG fallback — exact pixels are
  `read_crop()`'s job (it returns the raw PIL image, unencoded).
- Tiles are always sent from Python only. The JS side never echoes tile
  data back (the trait is write-once from Python per update; JS just
  merges each push into its tile map).

## 6. Frontend (JS view)

A small custom widget view (`frontend/`, npm name `jupyter-islide`, one
view, no build deps beyond `@jupyter-widgets/base`). This is the standard
ipywidgets route and works identically in classic notebooks and
JupyterLab. The canvas view is the only view.

### 6.1 DOM layout (implemented in `view.js`)

```
<div.islide-view>
  <div.islide-canvas-wrap>
    <canvas.islide-canvas>           ← tiles + overlay image (device-pixel-ratio aware)
    <canvas.islide-annotations>      ← annotation shapes in slide coords (same size)
    <div.islide-minimap>
       <img.islide-minimap-img>      ← slide overview (top-level JPEG)
       <canvas.islide-minimap-rect>  ← current-viewport rectangle
    </div>
  </div>
  <div.islide-toolbar>
    [fit] [1:1] [annotate] [ruler] [del] [label] [color]
    α <range>   zoom readout "2× · 500 µm/px"   cursor "23000, 16457"   status
  </div>
</div>
```

`del` / `label` / `color` are disabled until a feature is selected;
`annotate` is pressed while drawing, `ruler` while measuring. The α
slider is the annotation layer's
opacity (view-local, 0–1). The full-slide overlay image is **not** a
separate layer in the DOM — the compositor draws it on the tile canvas
between the tiles and the annotations, at `overlay_alpha` opacity.

### 6.1.1 Package layout & registration

```
frontend/
  tilemath.js    pure math: fitZoom, zoomAtCursor, panTransform,
                 tileScreenRect, visibleTiles, viewportL0Bbox, selectLevel
  compositor.js  drawScene(ctx, {transform, meta, tileGeo, images, levelAlphas, overlay})
                 — the only place tile pixels are drawn; pure over a ctx
  blend.js       level cross-fade: levelAlphas(transition, zoom, ds, now) (pure)
  annotations.js drawAnnotations(ctx, {transform, annotations, …}) — the overlay
                 pass; hitTest / vertex+segment hit tests / draw helpers (pure)
  polydraw.js    drawing-mode state machine + drawDraftPolygon (pure)
  ruler.js       ruler-measurement state machine + drawRuler (pure)
  model.js       SlideModel extends DOMWidgetModel (defaults only)
  view.js        SlideView extends DOMWidgetView (canvas, mouse, minimap, toolbar)
  defaults.js    SLIDE_MODEL_DEFAULTS — the trait names shared with Python
                 + ISLIDE_MODULE_VERSION
  wirecheck.js   wire-contract check: parseWireVersion / wireWarnings (pure)
  labextension.js  registers the module with IJupyterWidgetRegistry
  index.js     re-exports (npm "main")
  style/index.css
```

Registration (base-6 pattern, verified against `@jupyter-widgets/base`
and `jupyter-widgets-jupyterlab-manager`):

```js
registry.registerWidget({
  name: 'jupyter-islide',    // must equal _model_module
  version: 'x.y.z',          // must satisfy _model_module_version (semver)
  exports: { SlideModel, SlideView },  // keys = _model_name/_view_name
});
```

The manager resolves the Python widget's `_model_module` /
`_model_module_version` through this registry
(`semver.maxSatisfying` over registered versions) and instantiates the
`_model_name` class, then creates a view per the `_view_name` export.
Views use the base-6 lifecycle: subclass `DOMWidgetView`, override
`render()` (`this.el` already exists), bind with
`this.listenTo(this.model, 'change:<attr>', …)`, and send state with
`this.model.set(attr, value); this.model.save();`.

**Wire contract check** — the manager's semver match gates
instantiation but cannot see drift in *synced trait names*. So
`SlideModel` snapshots the comm state's trait names in its constructor
(the server-side set is unrecoverable from `this.attributes` once
Backbone merges the JS defaults in), and `SlideView._checkWireContract()`
runs `wireWarnings()` at view attach: the kernel-declared
`_model_module_version` / `_view_module_version` must equal the
extension's registered version (both directions); the kernel must not
send trait names this frontend's contract does not include (the `defaults()` keys plus the base-deserialized `serializers` keys — e.g. ipywidgets' `DOMWidget` also syncs `layout`, which the base model deserializes natively and `defaults()` does not declare); and the
comm state (shape guard for "full state": the six identity traits
present) must not be missing data traits this frontend expects. Any
mismatch shows a warning banner above the canvas and logs each issue to
the console — the view still renders best-effort (missing traits fall
back to the JS defaults). Pure functions, tested in
`test/wirecheck.test.js`.

### 6.2 Interactions → state

| Input | Effect |
|---|---|
| wheel / trackpad pinch | zoom about the cursor; `zoom` continuous, clamped to `[fit_zoom/4, 16]` (the fit floor — fit zoom of the view's actual canvas — and the 16× ceiling match the Python-side clamp in `_set_viewport_sync`); the wheel delta is normalised by `deltaMode` (pixels / lines / pages) and capped per event before it becomes a zoom factor, so one notch zooms the same amount in Chrome and Firefox (`tilemath.wheelZoomFactor`) |
| left drag (≥ 4 px) | pan (in both modes) |
| right drag | pan (in both modes) |
| minimap click/drag | center viewport on that point |
| toolbar **fit** / **1:1** | fit slide / 1:1 (the −/+ zoom buttons were dropped — wheel zoom covers them) |
| toolbar **annotate** | toggle drawing mode (the visible entry point; pressed while drawing; **A** stays the alias) |
| key **A** | toggle drawing mode (enter / save-and-exit) |
| toolbar **ruler** | toggle ruler mode — drag to measure (the visible entry point; pressed while measuring; **R** stays the alias) |
| key **R** | toggle ruler mode |
| left drag (ruler mode) | measure the line under the drag — its length is labeled at the midpoint in µm and level-0 px (a still click clears the measurement; right drag still pans) |
| key **Esc** (drawing mode) | cancel: discard the draft, exit |
| key **Esc** (ruler mode) | clear the measurement, exit ruler mode |
| left click (drawing mode) | append a polygon vertex (a ≥ 4 px left drag is still a pan) |
| left click (idle) | hit-test the annotations at the cursor: hit → select (thick accent highlight), miss → deselect; a ≥ 4 px drag is still a pan |
| toolbar **del** / **label** / **color** (a feature selected) | remove the selected feature / attach or edit its label / set its stroke color and fill (incl. clearing the fill) |
| vertex-handle drag (a feature selected, in either mode) | move one position — optimistic local preview, committed on release |
| still click within 320 screen px of a selected feature's segment (drawing mode) | insert a vertex at the click into the closest segment (dashed preview + ghost vertex as the cursor nears) |
| α slider | annotation layer opacity (view-local) |

All navigation mutates the **viewport trait** — the *only* JS→Python
channel for navigation. The wire form is
`{cx, cy, zoom, canvas_w}`: slide-center + zoom plus the canvas *width*
(the width is JS-owned — the view's actual width after sidebar resizes —
while the canvas *height* never crosses the wire: the `canvas_h` synced
trait is the source of truth on both sides, so Python can plan exactly
what the view sees, and programmatic `set_zoom`/`center_on` round-trip
through the same shape). The view is the **sole writer** of `viewport`
from JS: it never echoes Python's viewport back, it only sends
interaction-driven updates (debounced 120 ms,
coalesced by Python onto one background render thread).

Between round-trips the view keeps a **local transform**
(`{cx, cy, zoom, canvasW, canvasH}`) and reprojects the *same* tile
geometry (`tile_geo`, absolute level-pixel crops) under it — pan/zoom is
instant, then the debounced sync triggers the next Python tile pass. The
sync is scheduled on every pan move, not only on release: while a drag
is in flight the kernel is already planning/fetching the region the
viewport is moving into, and the center-first per-chunk pushes (§6.6.2)
land progressively during the drag — the trailing edge fills in roughly
one 1024-px-block read behind the pointer instead of waiting for
release. A superseded mid-drag pass is harmless (the JS side only
merges, and its chunks are grid-anchored slide tiles that land in the
image LRU). Cached tiles are untouched by all of this: they reproject
locally and draw on the same frame as the pointer move. The view caches
decoded tile images (draw-order LRU — drawn tiles are touched on draw,
`image_cache_max` entries, default 1000) so back-pans are canvas-only
and eviction only ever takes off-screen tiles.

The annotation updates are the same shape of one-way updates
(`last_polygon`, §6.4; `annotation_edit`, §6.5), so the same round-trip
covers everything and Python can replay state after a kernel restart of
the widget.

The canvas is DPR-aware: backing store is `clientSize × devicePixelRatio`,
drawing in CSS pixels (`setTransform(dpr, 0, 0, dpr, 0, 0)`). Resizes go
through a `ResizeObserver`, which updates the transform's canvas size,
**redraws synchronously** (the RO callback runs after layout but before
paint, so the frame that shows the new box is already drawn at the new
size — deferring the draw one frame to `requestAnimationFrame`
CSS-stretches the old backing store, which reads as squished tiles while
JupyterLab animates the sidebar) and re-syncs. `_drawNow` additionally
re-syncs the transform to the live canvas size if the RO has not caught
up, so scene layout and backing store always share a size.

### 6.3 Annotation overlay

Annotations enter as a GeoJSON document from Python and are rendered on
the second canvas: each feature becomes one of three draw primitives —
markers (`Point`/`MultiPoint`), an open path (`LineString`), or an evenodd
ring set (`Polygon`/`MultiPolygon`) — culled to the viewport and drawn
with screen-constant styling (black stroke / transparent fill defaults;
per-feature `label` / `color` / `fill` properties; the α slider's
opacity). The `annotations` trait **is** the document: a restricted
canonical GeoJSON `FeatureCollection` in level-0 px (one `{id, geometry,
properties}` feature per shape, unique string ids). The full form —
source geometries, normalization rules, validation errors, the
`properties` contract — is specified in
[annotations.md](annotations.md).

### 6.4 Polygon drawing

Key **A** (or the toolbar **annotate** button) toggles drawing mode:
crosshair cursor, live draft (vertex dots, segments, dashed closure to the
cursor). Left click appends a vertex; a ≥ 4 px drag pans; wheel/minimap
work live; **Esc** cancels (discards the draft); the second **A** saves —
the view sets `last_polygon` (a bare open ring in level-0 px, JS→Py),
Python normalizes it (≥ 3 non-collinear finite points, else discarded
with a warning and a status line) and appends a `Polygon` feature with a
fresh non-colliding id (`a0`, `a1`, …). No programmatic draw API —
drawing is a view interaction; the result lands in `v.annotations`
like everything else. Details in
[annotations.md](annotations.md).

### 6.4.1 Ruler measurement (view-local; `frontend/ruler.js`)

The toolbar's **ruler** button (alias **R**) toggles a measurement mode
mutually exclusive with polygon drawing (entering either clears the
other's live draft / measurement). In ruler mode a **left press** starts
a measurement at the cursor and the **drag** moves its far end — no pan
(right drag still pans; wheel zoom still works and reprojects the line,
which is stored in level-0 px). On release the line and its label stay;
a new drag replaces them, a **still click** clears them, and **Esc**
(or the button again) exits the mode. The label at the line's midpoint
shows the length in micrometers — the level-0 distance times the `meta`
mpp — and in level-0 pixels (e.g. `200 µm · 400 px`; pixels only when
the slide has no mpp). The measurement is pure view-local state
(`{active, line}`, level-0 px, unclamped — `ruler.js`'s state machine,
its `formatMeasure` formatting, and its `drawRuler` line+ticks+label
render); it never touches the annotation document and never crosses the
wire.

### 6.5 Annotation editing

In idle mode a left click hit-tests the annotations (polygon evenodd
interior/outline, line distance tolerance, point radius, topmost first) →
selection (thick accent highlight, drawn last); a miss clears it;
navigation keeps it; entering drawing mode clears it. While selected, the
toolbar's **del** / **label** / **color** act, and vertex handles appear
at every position: dragging one moves that position (optimistic local
preview committed on release), and in drawing mode a still click within
320 screen px of a segment previews a vertex insertion there.

Every edit rides the JS→Py `annotation_edit` trait — a **last-event
command slot** `{op, id, …}` with `op` ∈ `delete | set_label | set_color |
set_vertex | add_vertex`. Python applies it with the pure `apply_edit`
(idempotent over the current document, so replay after a widget
re-attach is safe) and pushes the whole updated `annotations` set. A stale
id → no push, status `edit ignored: unknown annotation id`; a refused
vertex edit (bad index / non-finite / coincident / degenerate result) →
`ValueError` from `apply_edit`, status `edit ignored: <reason>`, document
untouched. Details in
[annotations.md](annotations.md).

### 6.6 Smooth zoom: level cross-fade, center-first fetch

Two OpenSeadragon ideas make its zoom smooth — a temporal cross-fade
across level changes and viewport-center-first tile fetch. Both are ported
*as ideas* (not code) into the push architecture. The design rule stands:
**Python owns all state and decoding; the JS view is a compositor**
(§3). The cross-fade adds no wire (view-local draw policy); the
§6.6.2 per-chunk push changes *how* the tile set is delivered (last-event
`tiles`/`tile_geo` pushes + an attach `resync` counter), and that delivery
shape is what the current Wire version pins.

#### 6.6.1 Level cross-fade (view-local draw policy; `frontend/blend.js`, pure module)

Without it, a zoom that crosses a level boundary swaps `tile_geo`
wholesale: the old level vanishes and the new one pops in at 100 % the
moment the push lands. The cross-fade (OSD's `blendTime` idea) instead:

- **Accumulated tile map.** The view already merges `tiles` into
  `this._images` (draw-order LRU, `image_cache_max` entries: drawn tiles
  are re-queued at the MRU end each frame, so
  eviction only ever takes off-screen tiles — a cap below the visible tile
  count is the exception). `tile_geo` accumulates the same way:
  a view-local `_tileGeo` map merged per push, evicted in lockstep with
  `_images` (same key, same budget). `drawScene` draws from `_tileGeo`,
  not the latest trait value — so the level a zoom is *leaving* stays on
  screen while the level it is *entering* fills in tile by tile.
- **Per-level alpha** — pure
  `levelAlphas(transition, zoom, levelDownsamples, now) -> {level: alpha}`:
  - `selected(z)` = the §4 rule (the largest `L` with `ds[L] <= 1/z`),
    mirrored as `selectLevel` in `tilemath.js` and unit-tested against
    `plan.select_level` on a shared downsample table.
  - A **transition** is recorded when `selected(z)` changes between two
    consecutive frames: `{from, to, start}` (either direction).
  - During a transition (default `BLEND_MS = 300`): the **new** level
    draws at alpha 1, the **old** level at `1 − (now − start)/BLEND_MS`
    (clamped); other levels at 0. No transition: the selected level at
    1, others 0.
  - Same-level pushes (a pan) never start a transition — tiles appear at
    full alpha as they arrive.
  - The fade is the only continuous loop in the view: a transient rAF
    loop runs only while a transition is live (stepped with real frame
    deltas); between transitions the view redraws on events, so idle CPU
    stays 0 (§9).
- **Compositor** (`drawScene` takes `levelAlphas`): checkerboard
  background, then the whole-slide overview underlay (the minimap image
  stretched over the slide's screen rect — a blurry preview under the
  not-yet-loaded tiles inside the slide; the `overview` parameter,
  view-local, no wire), then present levels **coarsest first** (finest
  on top, OSD draw order), each pass at its `globalAlpha`, seam margin
  and DPR handling unchanged. The
  coarse-on-bottom ordering means the fading old level covers the screen
  while the new level's tiles land on top of it — no holes at either end
  of the fade.
- Big zoom jumps that skip an intermediate level fade directly
  (old level out, endpoint in); OSD behaves the same.

Memory: the cross-fade transiently holds two levels; the `image_cache_max` image
LRU is sized for this (a 960×540 canvas needs well under 100 tiles per
level). Tile *transfer* is unchanged — the kernel pushes exactly the
plan's level per viewport; the fade is over data already in transit/on
screen, not extra bytes.

#### 6.6.2 Center-first fetch (Python: `plan.py` + `fetch.py` + `widget.py`)

OSD's priority queue exists because its browser fetches are independent
HTTP jobs; ours are sequential local `read_region` calls on one thread,
so the ported *idea* is **fetch order = viewport center first**,
implemented as a pre-sorted chunk list (the chunks are all known at plan
time — no heap):

- `ReadPlan` carries `chunks`: the viewport's grid cells grouped into
  **grid-anchored blocks of 4×4 tiles** (1024 level px); a chunk's read
  rect = the union of its missing cells (each clamped to the level bounds)
  — the exact §5 invariant, so the `(level, tx, ty)` cache key and the
  viewport-invariance regression test are untouched. Chunks ordered by
- `fetch_chunk` (the public fetch layer; the render path, §6.6.2, calls
  it once per chunk, center-first) reads one `read_region` per chunk —
  a chunk is skipped when every tile in it is cached; otherwise one
  `read_region` for the union of its missing cells, crop, cache — the
  §5.1 "one big read, crop in Python" strategy, just smaller and ordered.
  ~4 chunks for a
  1280×720 canvas; the extra decode setups are cheap against a single
  viewport-sized read.
- **Per-chunk push** (this is what makes center-first visible):
  `_render_once` pushes `tiles`/`tile_geo` **once per chunk**, in the
  plan's viewport-center-first order, each chunk after its own
  `read_region` + encode lands — the center chunk is on screen without
  waiting for the rest of the pass, and it is not re-sent in a
  follow-up push (a single-chunk plan pushes exactly once). The trait
  *semantics* are the **last chunk pushed** (last-event slots, like
  `last_polygon` / `annotation_edit`): the JS view accumulates a
  render's pushes (its image cache is a merge, not a replace), so after
  a render the view holds the full viewport while the traits hold the
  last chunk. Re-attach seeding stays correct because the JS view bumps
  a `resync` counter (JS→Py last-event) once per attach and the Python
  observer re-renders the current viewport — needed because the
  fit-echo alone can be a no-op (traitlets fires no observer for a
  value-equal viewport set). A partial push from a superseded viewport
  is harmless: the JS side only merges, and the render loop's
  coalescing re-plans from the latest viewport. Comm cost: *less* than
  the old two-stage push — N chunk-sets instead of N+1 (the center chunk
  is no longer re-sent), and the same for single-chunk plans (one push
  either way). **Display after construction.** Slide opening is
  synchronous in the constructor, so by the time `display(v)` runs the
  widget's state is complete (open slide, fit viewport, initial tiles):
  the first comm state carries the full snapshot, and the view attaches
  to a consistent, already-open widget.

#### 6.6.3 Out of scope

Animated pan/zoom (springs — wheel/drag/minimap/toolbar and programmatic
`center_on`/`set_zoom` apply instantly; the cross-fade is the only
animation), WebGL compositing, off-screen prefetch (the LRU covers
back-pans), per-tile (sub-level) fades, parallel fetch threads, touch
pinch, keyboard navigation, OSD-style reference strip. Unchanged: the 120
ms debounce, `read_crop`, the Python API, `TileCache` (count budget,
keying), the OpenSlide backend.

## 7. Python API

```python
from islide import SlideViewer

v = SlideViewer("sample.svs")   # opens the slide synchronously
                               # (the constructor blocks until open,
                               #  and raises on open failure)
                               # (the planning canvas *width* is not a
                               # constructor argument: it is JS-owned —
                               # the view measures its real width and
                               # reports it in the wire form. An internal
                               # default (960) backs only the headless
                               # pre-attach initial fit.)
                               # tile_size (default 256) — the grid cell (px)
                               # of the per-level read plan
display(v)                     # display right after construction: the
                               # widget's first comm state already carries
                               # the full state (open slide, fit viewport,
                               # initial tiles)

# programmatic navigation (slide coords = level-0 px)
v.center_on(120_000, 80_000)
v.set_zoom(2.0)                # clamped to [fit/4, 16]
v.set_zoom(1.0, cx=50_000, cy=40_000)   # zoom + center in one call
bbox = v.viewport_bbox()       # (x0, y0, x1, y1) in slide coords, clamped

# data out
img = v.read_crop(bbox)        # PIL Image at level 0 (RGBA)
img = v.read_crop(bbox, level=2)  # same region, level-2 resolution
                               # ValueError above max_read_pixels
                               # (default 100 million; also caps the
                               # level read for the minimap)

# full-slide overlay (e.g. a model heatmap PNG at the slide's
# get_thumbnail scale) — over the tiles, under the annotations
v.set_overlay("heatmap.png", alpha=0.6, transparent=(0, 0, 0))
v.clear_overlay()

# annotations (level-0 slide px; str / Path or a parsed dict)
v.set_annotations("roi.geojson")
v.clear_annotations()
v.annotations                  # the canonical document — the GeoJSON export itself (§6.3)

# drawing: key A in the view, left-click the vertices, key A again
# saves — the polygon lands in v.annotations (no programmatic draw API)

# annotation editing — the same ops the view's del/label/color buttons
# and vertex drag/insert issue; ids from v.annotations
v.delete_annotation("a3")
v.set_annotation_label("a3", "tumor")     # None / "" clears the label
v.set_annotation_color("a3", color="red", fill=None)  # None = default
v.set_annotation_vertex("a3", 0, 100.0, 200.0)   # move flat position 0
v.add_annotation_vertex("a3", 1, 50.0, 80.0)     # insert at flat segment 1
# (x, y level-0 px; flat indices = canonical position/segment order,
#  docs/annotations.md)

v.close()                      # waits for the render loop, closes the slide handle
```

Widget identity (must match the JS module, §6.1.1):
`_model_name="SlideModel"`, `_view_name="SlideView"`,
`_model_module="jupyter-islide"`, and `_model_module_version` — the
**wire** version, bumped when the trait contract
changes (the canonical annotation document, §6.3), independent of the
package version.

Traits (the comm contract; synced names are guarded by a cross-language
test — Python trait set == `frontend/defaults.js` keys):

| Trait | Dir | Type | Notes |
|---|---|---|---|
| `slide_open` | Py→JS | bool | always `True` once the widget is constructed (open is synchronous in the constructor; a failed open raises before the widget exists) |
| `meta` | Py→JS | dict | `{dimensions, level_count, level_downsamples, level_dimensions, mpp, vendor}` |
| `viewport` | JS⇄Py | dict | `{cx, cy, zoom, canvas_w}` (level-0 center + zoom + canvas width; the canvas height is not in the wire form — see `canvas_h`) |
| `canvas_h` | Py→JS | int | on-screen viewport height (CSS px), user-settable at construction or runtime; the JS view applies it to the canvas, and the Python observer re-plans the current viewport at the new height (never crosses the wire) |
| `image_cache_max` | Py→JS | int | the single tile cache cap (tile count, default 1000): the JS view's decoded image cache *and* the kernel `TileCache` (encoded data URLs; both LRU, same keys); user-settable at construction or runtime; a decrease re-limits both caches |
| `tiles` | Py→JS | dict | `{"level:tx:ty": dataURL}` — last-event slot: a render pushes one chunk at a time (viewport-center-first, §6.6.2), so the trait holds the **last chunk** while the JS view accumulates the render's pushes (merges, never evicts per push) into the full viewport |
| `tile_geo` | Py→JS | dict | `{"level:tx:ty": [level, ox, oy, cw, ch]}` — absolute level-pixel crop origin + size; the view reprojects this under its local transform |
| `minimap_img` | Py→JS | dataURL | whole-slide overview (top-level JPEG), set once |
| `overlay_img` | Py→JS | dataURL | full-slide overlay image as a PNG data URL (`""` = none); drawn by the compositor over the tiles, under the annotations |
| `overlay_alpha` | Py→JS | float | overlay opacity in [0, 1], default 0.5 |
| `annotations` | Py→JS | dict | the canonical annotation document — a restricted GeoJSON `FeatureCollection` in level-0 px (§6.3); imports, drawn polygons, and edits all land here |
| `last_polygon` | JS→Py | list | the just-saved drawn polygon — bare open ring `[[x, y], …]`, level-0 px (`null` = none yet); Python validates and appends a `Polygon` feature to `annotations` |
| `annotation_edit` | JS→Py | dict | the last issued edit command — `{op: "delete" \| "set_label" \| "set_color" \| "set_vertex" \| "add_vertex", id, …}` (`null` = none yet); Python applies it with `apply_edit` and pushes the updated `annotations` (§6.5) |
| `resync` | JS→Py | int | attach re-render counter (last-event, like `last_polygon`): the view bumps it once per attach; Python re-renders the current viewport — the full-set re-push against the partial attach seed (§6.6.2) |
| `status` | Py→JS | str | status line (open progress / error / last render's level·tile info; the live zoom·µm/px is the JS readout's) |

### 7.1 `SlideBackend` (the seam for future remotes)

```python
class SlideBackend(Protocol):
    dimensions: tuple[int, int]
    level_count: int
    level_downsamples: tuple[float, ...]
    level_dimensions: tuple[tuple[int, int], ...]
    mpp: float | None
    def read_region(self, location, level, size) -> Image.Image: ...
    def thumbnail(self, size) -> Image.Image: ...
    def close(self) -> None: ...
```

`OpenSlideBackend` implements this over `openslide.open_slide(path)`. A
future `HTTPBackend` (openslide-server) or `S3Backend` slots in without
touching the widget.

`OpenSlideBackend.from_object(slide)` wraps an *already-opened* object
that duck-types the openslide OO API surface (`properties`, `dimensions`,
`level_count`, `level_downsamples`, `level_dimensions`, `read_region`,
`get_thumbnail`, `close`) — the seam for custom slide libraries that
mirror openslide's API over other slide types (no `openslide` import
needed; the backend closes the wrapped object). The viewer exposes it as
a keyword-only `slide=` constructor argument, mutually exclusive with the
path.

## 8. Verified OpenSlide / openslide-python API notes

The contract `islide/backend.py` relies on, verified against the current
openslide-python / libopenslide pair on the generic-TIFF vendor
(properties-not-callables, `read_region` out-of-bounds and location-anchor
behavior, why `get_best_level_for_downsample` is not used, …): see
[openslide-api.md](openslide-api.md).

## 9. Performance budget (targets)

| Metric | Target |
|---|---|
| Time to first pixel (local file, after kernel import) | < 2 s on a typical SVS (open is synchronous in the constructor; minimap first) |
| Pan responsiveness (cached region) | ≤ 1 frame of perceived lag; tiles already on JS side |
| Pan into uncached region (drag in flight) | the viewport syncs every 120 ms **during** the drag (not only on release), so the kernel fetches behind the pointer: center-first, ≤ ~300 ms per 1280×720 pass on a local NVMe, chunks landing progressively |
| Zoom into uncached region | viewport-center chunk first: the center visible within one 1024 px-block read + round trip (≤ ~200 ms); each remaining chunk is pushed as its own read lands, in the same render pass |
| Tile transfer per full viewport | ≤ ~400 KB (≈ 20 tiles × 20 KB JPEG) at a zoom the pyramid matches; the worst zoom of a pyramid step costs up to `step²` more reads (§4) — measured peaks at 1280×720 with 256 px tiles: 77 tiles / 5.0 MP read (~1.5 MB JPEG) on a 2×-step slide, 252 tiles / 16.5 MP (~5 MB, 24 chunks) on a 4×-step slide |
| Steady-state memory (cache on) | ≤ ~256 MB in the JS view worst case (`image_cache_max` 1000 tiles × ≤ 256 KB decoded) + the kernel `TileCache` (same tile count, encoded JPEG data URLs — much less) + slide handle overhead |
| Idle CPU | 0 (no polling; everything is trait-driven) |

The §4 level rule buys sharpness with reads: at the worst zoom of a gap the
canvas shrinks by 1/step, so a plan reads a full pyramid step finer than the
screen strictly needs — up to `step²` the tiles, while the *displayed* pixels
never change. Measured over a zoom ladder at 1280×720, 256 px tiles: a
2×-step slide (CMU-1, Mirax, most pyramidal TIFFs) peaks at 77 tiles /
5.0 MP where the coarser choice would read 19 / 1.3 MP — 4× the reads, about
1.5 MB on the wire, one render pass, inside the canvas budget; a 4×-step
slide (Aperio/Hamamatsu) peaks at 252 tiles / 16.5 MP across 24 chunks
(~5 MB), which is not. If that ever hurts, `tile_size` is the cheap knob —
the same pixels in fewer reads and messages, at the cost of coarser
cache/LRU granularity. The other way out is `deepzoom`'s: shrink each tile in
Python to a quantized display scale so the wire carries the *display*
resolution, which needs virtual levels in the cache key and display-px
geometry on the wire — out of scope (§6.6.3).

Explicit non-goals: no prefetching of off-screen tiles (the LRU cache
makes back-pans free, which covers 90 % of the benefit); no
multi-threaded fetch pass.

## 10. Testing

Two suites, no browser required — Python (`python -m pytest tests/`)
and JS (`cd frontend && node --test test/`). Because the widget is a
plain Python object until displayed, the whole Python-side state machine
is tested headless, and the JS pure modules are tested against mock 2D
contexts. Full per-file coverage table, the test slide sourcing, and the
cross-language trait-contract guard:
[testing.md](testing.md).

Two notes that stay here:

- The integration path runs against a real slide (`data/CMU-1.tiff`,
  downloaded from openslide-testdata at test time, not committed).
  Redistributable example slides for docs remain to be found — the
  package itself is MIT-licensed (repo `LICENSE`), but a small WSI suitable
  for docs/examples needs its own open license.
- The DOM/event wiring in `view.js` is thin over the pure modules and is
  verified by the manual matrix (classic nb / lab / ×2 DPR) when a
  browser is available.

## 11. Packaging & Dependencies

Layout, the version-sync rules (package version vs. the wire
version), the dependencies (Python / libopenslide / JS), and the release
mechanism — `hatchling` + the `hatch-jupyter-builder` hook builds the
extension at wheel-build time so a single `pip install jupyter-islide`
carries both the Python API and the pre-built JupyterLab extension:
[packaging.md](packaging.md).
