"""``read_crop`` at lower levels, and the ``max_read_pixels`` cap.

Runs without openslide installed: the slide is a fake that
records its reads, so a refused read can be shown to never reach it.
"""
from __future__ import annotations

import ipywidgets
import pytest
from PIL import Image

from islide import OpenSlideBackend, SlideViewer


class FakeSlide:
    """Opaque levels; like openslide, a read past the edge is transparent."""

    path = "fake://slide"
    properties: dict[str, str] = {}

    def __init__(self, *level_dimensions):
        self.level_dimensions = level_dimensions
        self.dimensions = level_dimensions[0]
        self.level_count = len(level_dimensions)
        w, h = self.dimensions
        # openslide's rule: the mean of the two axis ratios
        self.level_downsamples = tuple(
            (w / lw + h / lh) / 2 for lw, lh in level_dimensions
        )
        self.reads: list[tuple] = []
        self.thumbnails = 0
        self.closed = False

    def read_region(self, location, level, size):
        self.reads.append((location, level, size))
        ds = self.level_downsamples[level]
        x, y = int(location[0] / ds), int(location[1] / ds)
        lw, lh = self.level_dimensions[level]
        img = Image.new("RGBA", size)
        img.paste((level, 0, 0, 255), (0, 0, max(0, lw - x), max(0, lh - y)))
        return img

    def get_thumbnail(self, size):
        self.thumbnails += 1
        return Image.new("RGB", size)

    def close(self):
        self.closed = True


def _open_viewers() -> set:
    widgets = ipywidgets.widget._instances
    return {k for k, w in widgets.items() if isinstance(w, SlideViewer)}


def _opaque(img) -> bool:
    return img.getchannel("A").getextrema() == (255, 255)


@pytest.fixture
def pyramid():
    slide = FakeSlide((4003, 2002), (1000, 500), (250, 125))
    viewer = SlideViewer(slide=slide)
    slide.reads.clear()
    yield viewer, slide
    viewer.close()


def test_read_crop_scales_the_size_to_the_level(pyramid):
    viewer, slide = pyramid
    img = viewer.read_crop((400, 800, 1200, 1200), level=1)
    assert img.size == (200, 100)
    # the location stays in level-0 px, as openslide expects
    (location, level, size), = slide.reads
    assert location == pytest.approx((400, 800), abs=4) and level == 1
    assert size == (200, 100)


def test_read_crop_defaults_to_level_0(pyramid):
    viewer, slide = pyramid
    assert viewer.read_crop((400, 800, 1200, 1200)).size == (800, 400)
    assert slide.reads == [((400, 800), 0, (800, 400))]


@pytest.mark.parametrize("level", [0, 1, 2])
def test_read_crop_of_the_whole_slide_is_the_whole_level(pyramid, level):
    viewer, slide = pyramid
    img = viewer.read_crop((0, 0, *slide.dimensions), level=level)
    assert img.size == slide.level_dimensions[level]
    assert _opaque(img)


def test_read_crop_of_the_whole_slide_with_unequal_axis_ratios():
    # 4.0006 and 4.006: the mean downsample gives 4997 columns, not 5000
    viewer = SlideViewer(slide=FakeSlide((20003, 2003), (5000, 500)))
    try:
        img = viewer.read_crop((0, 0, 20003, 2003), level=1)
        assert img.size == (5000, 500)
        assert _opaque(img)
    finally:
        viewer.close()


def test_read_crop_smaller_than_a_level_pixel_is_one_pixel(pyramid):
    viewer, _ = pyramid
    assert viewer.read_crop((0, 0, 3, 3), level=2).size == (1, 1)
    # the slide's last pixel gives the level's last pixel, not one past it
    img = viewer.read_crop((4000, 2000, 4003, 2002), level=2)
    assert img.size == (1, 1)
    assert _opaque(img)


@pytest.mark.parametrize("level", [-1, 3])
def test_read_crop_rejects_a_level_the_slide_does_not_have(pyramid, level):
    viewer, slide = pyramid
    with pytest.raises(ValueError, match=r"level must be in 0\.\.2"):
        viewer.read_crop((0, 0, 100, 100), level=level)
    assert slide.reads == []


def test_read_crop_refuses_more_than_max_read_pixels():
    slide = FakeSlide((4000, 2000), (1000, 500))
    viewer = SlideViewer(slide=slide, max_read_pixels=500_000)
    try:
        slide.reads.clear()
        with pytest.raises(ValueError, match="max_read_pixels"):
            viewer.read_crop((0, 0, 4000, 2000))
        assert slide.reads == []
        # exactly at the cap is allowed
        assert viewer.read_crop((0, 0, 4000, 2000), level=1).size == (1000, 500)
    finally:
        viewer.close()


def test_opening_refuses_a_minimap_read_above_max_read_pixels():
    slide = FakeSlide((4000, 2000))
    with pytest.raises(ValueError, match="no smaller level that suits the minimap"):
        SlideViewer(slide=slide, max_read_pixels=500_000)
    assert slide.thumbnails == 0 and slide.reads == []
    # the caller's slide is still open, so the advice in the message works
    assert not slide.closed
    SlideViewer(slide=slide, max_read_pixels=None).close()
    assert slide.closed


def test_a_refused_path_closes_the_slide_and_the_widget(monkeypatch):
    slide = FakeSlide((4000, 2000))
    monkeypatch.setattr(
        "islide.widget.OpenSlideBackend",
        lambda path: OpenSlideBackend.from_object(slide),
    )
    before = _open_viewers()
    with pytest.raises(ValueError, match="max_read_pixels"):
        SlideViewer("some/path.svs", max_read_pixels=500_000)
    assert slide.closed
    assert _open_viewers() <= before


def test_the_cap_does_not_overflow_with_numpy_like_dimensions():
    np = pytest.importorskip("numpy")
    slide = FakeSlide((4000, 2000))
    slide.level_dimensions = ((np.int32(50_000), np.int32(50_000)),)
    with pytest.raises(ValueError, match="50,000 x 50,000"):
        SlideViewer(slide=slide)


def test_the_minimap_check_picks_the_level_openslide_reads():
    # the overview's downsample equals the requested one exactly; going
    # through a zoom (1 / (1 / x)) would miss it and check level 0
    slide = FakeSlide((10003, 10003), (180, 180))
    SlideViewer(slide=slide, max_read_pixels=500_000).close()
    assert slide.thumbnails == 1


@pytest.mark.parametrize("cap", [0, -1])
def test_max_read_pixels_must_be_positive(cap):
    with pytest.raises(ValueError, match="must be > 0 or None"):
        SlideViewer(slide=FakeSlide((400, 200)), max_read_pixels=cap)


def test_max_read_pixels_none_removes_the_cap():
    slide = FakeSlide((20_000, 10_000), (1000, 500))
    viewer = SlideViewer(slide=slide, max_read_pixels=None)
    slide.read_region = lambda location, level, size: size  # allocate nothing
    try:
        assert viewer.read_crop((0, 0, 20_000, 10_000)) == (20_000, 10_000)
    finally:
        viewer.close()
