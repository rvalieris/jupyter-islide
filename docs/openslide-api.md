# OpenSlide / openslide-python API notes

Verified against the openslide-python / libopenslide pair in the current dev
environment, on the generic-TIFF vendor (`data/CMU-1.tiff`). `islide/backend.py` is
the only module that touches openslide; the notes below are the contract it relies on.

- `openslide.open_slide(path) -> OpenSlide` (object-oriented API; the
  C-style `lowlevel` module also exists).
- **Properties, not callables** (easy to get wrong — older docs show the C
  call style):
  - `slide.dimensions -> (w, h)` (level 0)
  - `slide.level_count -> int`
  - `slide.level_downsamples -> (1.0, 2.0, 4.0, …)`
  - `slide.level_dimensions -> ((w0,h0), (w1,h1), …)`
- `slide.read_region(location=(x,y), level=L, size=(w,h)) -> PIL.Image`
  (mode `RGBA`). `location` is in level-0 coordinates; `size` is the region
  size (pixels at level L).
  - **Out-of-bounds** (verified, generic-TIFF vendor): the
    return is always exactly `size`, and out-of-bounds areas are filled with
    *transparent black* — compositing onto white before JPEG gives the
    expected white background at the slide edge. Fill color is
    vendor-dependent, but "always exactly `size`" holds.
  - **Location anchor** (verified, generic-TIFF vendor): the returned
    image's top-left is level pixel `floor(location / ds)` per axis
    (unaligned level-0 locations are accepted). Therefore to anchor a read
    at exactly level pixel `p` use `location = ceil(p * ds)` (see
    `islide/plan.py`'s grid anchor; tested for the real downsample factors
    of the test slide, including the non-integer ones).
- `slide.get_best_level_for_downsample(downsample) -> int` — returns the
  **last** level with `ds_level <= requested` (the libopenslide branches are:
  `requested < ds[0]` → level 0; else the last `i` with `ds[i] <= requested`;
  else the coarsest level). So it never up-scales *except* in its
  `requested < 1` branch — a request finer than level 0, where level 0 is all
  there is. That is the "can up-sample" caveat, and it is why `get_thumbnail`
  pairs the call with a LANCZOS **shrink** (`Image.thumbnail` only shrinks)
  and `deepzoom` with `tile.thumbnail(..., LANCZOS)`: both read *finer* than
  the target and resample down. `islide/plan.py`'s `select_level` is this
  same rule (largest `ds[L] <= 1/zoom`, DESIGN §4); the leftover factor
  `1/(ds·zoom)` is applied by the canvas rather than PIL (§5 step 4), and
  `tests/test_integration.py::test_select_level_matches_openslide` asserts
  the two selectors agree on the test slide across the viewer's zoom range.
- `slide.get_thumbnail(size=(w,h)) -> PIL.Image`
- `slide.properties` dict carries `openslide.mpp-x/y`,
  `openslide.objective-power`, `openslide.vendor`, per-level dims/ds, …
- `slide.color_profile` exists; islide ignores color management and
  documents it (no ICC processing in the pipeline).
