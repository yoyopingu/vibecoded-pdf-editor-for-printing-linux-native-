"""Shared defaults used by page-manager, merge and grayscale grids."""

from tools.thumbnail_size import card_height, default_card_width


def test_default_card_size_is_readable_on_small_and_large_screens():
    class Geometry:
        def __init__(self, width): self._width = width
        def width(self): return self._width

    class Screen:
        def __init__(self, width): self._width = width
        def availableGeometry(self): return Geometry(self._width)

    class Widget:
        def __init__(self, width): self._width = width
        def screen(self): return None if self._width is None else Screen(self._width)

    assert default_card_width(Widget(None)) == 260
    assert default_card_width(Widget(800)) == 260
    assert default_card_width(Widget(1920)) == 307
    assert default_card_width(Widget(5000)) == 380
    assert card_height(260) == 367
    assert card_height(380) > card_height(260)
