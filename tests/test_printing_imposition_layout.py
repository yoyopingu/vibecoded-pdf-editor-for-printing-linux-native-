"""Independent expectations for imposition ordering and geometry."""
from tools.printing.handling import (
    nup_order, poster_grid, preview_sheets, rotation_to_fit, sheet_size,
    poster_sheet_sizes, _tile_id, cut_mark_geometry)
from tools.pagebox import MM_TO_PT


def test_vertical_six_up_fills_columns_in_the_requested_direction():
    assert nup_order(6, 3, 2, 'v') == [0, 2, 4, 1, 3, 5]
    assert nup_order(6, 3, 2, 'vr') == [5, 3, 1, 4, 2, 0]
    assert nup_order(6, 3, 2, 'h') == [0, 1, 2, 3, 4, 5]
    assert nup_order(6, 3, 2, 'hr') == [5, 4, 3, 2, 1, 0]


def test_nup_auto_rotate_compares_both_grid_directions_on_same_stock():
    sizes = [(595, 842)] * 2
    paper = (595, 842)
    off = preview_sheets(sizes, paper, 1, "nup", {"count": 2, "nup_rotate": False})[0]
    on = preview_sheets(sizes, paper, 1, "nup", {"count": 2, "nup_rotate": True})[0]
    assert off.size == on.size == paper
    assert off.grid == (2, 1)
    assert on.grid == (1, 2)
    assert [slot.page for slot in on.slots] == [0, 1]
    assert all(slot.rotate for slot in on.slots)
    assert on.slots[0].rect[2] * on.slots[0].rect[3] > 1.8 * (
        off.slots[0].rect[2] * off.slots[0].rect[3])


def test_booklet_walks_every_face_including_blanks_and_sheet_ranges():
    sizes = [(200, 300)] * 5
    layouts = preview_sheets(sizes, (300, 400), 1, 'booklet', {})
    assert [[s.page for s in sheet.slots] for sheet in layouts] == [
        [0], [1], [2], [3, 4]]
    assert all(sheet.size == (400, 300) for sheet in layouts)
    layouts = preview_sheets([(200, 300)] * 8, (300, 400), 1, 'booklet',
                             {'side': 'back', 'bind': 'right', 'sheet_from': 2})
    assert [[s.page for s in sheet.slots] for sheet in layouts] == [[4, 3]]


def test_booklet_rotation_off_still_fits_the_whole_page():
    sizes = [(400, 200)] * 4
    off = preview_sheets(sizes, (200, 300), 1, 'booklet', {'booklet_rotate': False})
    on = preview_sheets(sizes, (200, 300), 1, 'booklet', {'booklet_rotate': True})
    slot = off[0].slots[0]
    assert not slot.rotate
    assert slot.rect == (0, 62.5, 150, 75)
    slot = on[0].slots[0]
    assert slot.rotate
    assert slot.rect == (25, 0, 100, 200)
    assert not rotation_to_fit((200, 200), (150, 200))


def test_poster_counts_real_source_sizes_and_every_selected_page():
    layouts = preview_sheets([(200, 300), (300, 200)], (200, 300), 1, 'poster',
                             {'tile_pct': 137, 'overlap_mm': 0})
    # Portrait source: 2 x 2. Landscape source: 3 x 1.
    assert [(layout.columns, layout.rows, layout.count) for layout in layouts] == [
        (2, 2, 4), (3, 1, 3)]
    assert layouts[0].size == (400, 600)
    assert layouts[1].size == (600, 300)
    assert layouts[0].step == (200, 300)
    assert all(abs(a - b) < 1e-6 for a, b in zip(layouts[0].artwork, (274, 411)))


def test_sheet_geometry_is_deterministic_and_never_invents_media():
    sizes = [(400, 200), (300, 600)]
    assert sheet_size((200, 300), 0, sizes, 'nup') == (200, 300)
    assert sheet_size((200, 300), 0, list(reversed(sizes)), 'nup') == (200, 300)
    assert sheet_size((200, 300), 0, sizes, 'nup', physical=True) == (200, 300)
    assert sheet_size((200, 300), 1, sizes, 'nup') == (200, 300)
    assert sheet_size(None, 1, sizes, 'nup') is None
    assert sheet_size(None, 1, sizes, 'booklet') is None
    assert preview_sheets(sizes, None, 1, 'nup', {}) == []


def test_poster_auto_orientation_minimises_tiles_per_source():
    sizes = [(250, 400), (400, 250), (400, 250)]
    expected = [(300, 200), (200, 300), (200, 300)]
    for physical in (False, True):
        sheets = poster_sheet_sizes(
            (200, 300), 0, sizes, physical=physical, tile_pct=100, overlap_mm=0)
        assert sheets == expected
        layouts = preview_sheets(
            sizes, (200, 300), 0, 'poster',
            {'tile_pct': 100, 'overlap_mm': 0}, physical=physical)
        assert [layout.paper for layout in layouts] == expected
        assert [layout.count for layout in layouts] == [2, 2, 2]
        assert [layout.artwork for layout in layouts] == sizes

    assert poster_sheet_sizes((200, 300), 0, [(400, 200)], tile_pct=137) == [(200, 300)]
    assert poster_sheet_sizes((200, 300), 0, [(400, 200)], tile_pct=200) == [(300, 200)]
    assert poster_sheet_sizes((200, 300), 0, [(160, 240)], tile_pct=250, overlap_mm=0) == [(200, 300)]
    assert poster_sheet_sizes((200, 300), 0, [(160, 240)], tile_pct=250, overlap_mm=10) == [(300, 200)]
    assert poster_sheet_sizes((300, 200), 0, sizes, tile_pct=100) == expected
    assert poster_sheet_sizes((200, 300), 1, sizes, tile_pct=100) == [(200, 300)] * 3
    assert poster_sheet_sizes((200, 300), 2, sizes, tile_pct=100) == [(300, 200)] * 3
    assert poster_sheet_sizes((200, 300), 0, [(200, 300)], tile_pct=100) == [(200, 300)]


def test_poster_counts_actual_overlap_coverage_without_changing_scale():
    assert poster_grid(200, 300, 200, 300, 200) == (2, 2, 2)
    assert poster_grid(200, 300, 200, 300, 200, 3) == (3, 3, 2)
    # Overlap only adds tiles where existing coverage is insufficient.
    assert poster_grid(200, 300, 200, 300, 100, 3) == (1, 1, 1)
    assert poster_grid(200, 300, 200, 300, 150, 3) == (2, 2, 1.5)
    # A fraction of a point beyond the sheet is real content, not rounding.
    assert poster_grid(100.5, 100, 100, 100, 100) == (2, 1, 1)
    assert poster_grid(100.001, 100, 100, 100, 100) == (1, 1, 1)


def test_poster_ids_stay_unique_beyond_twenty_six_rows():
    ids = [_tile_id(row, 0) for row in range(30)]
    assert len(set(ids)) == len(ids)
    assert ids[25:28] == ["Z1", "AA1", "AB1"]


def test_tiny_stock_cut_marks_shorten_instead_of_crossing():
    w = h = 10 * MM_TO_PT
    marks = cut_mark_geometry(w, h)
    left, right, bottom_left, bottom_right = marks
    assert left[0] + left[4] <= right[0] - right[4] + 1e-6
    assert left[1] + left[5] <= bottom_left[1] - bottom_left[5] + 1e-6
    assert right[0] - right[4] >= left[0] + left[4] - 1e-6
    assert bottom_right[1] - bottom_right[5] >= left[1] + left[5] - 1e-6


def test_poster_keeps_one_overview_per_source_even_with_millions_of_tiles():
    sizes = [(2000, 3000), (200, 300)]
    stock = (30, 40)
    opts = {"tile_pct": 400, "overlap_mm": 50}
    layouts = preview_sheets(sizes, stock, 1, "poster", opts)
    cols, rows, _ = poster_grid(*sizes[0], *stock, 400, 50)
    assert len(layouts) == 2
    assert layouts[0].count == cols * rows > 1_000_000
    assert layouts[0].artwork == (8000, 12000)
    assert layouts[1].artwork == (800, 1200)


def test_small_custom_stock_keeps_nup_slots_positive():
    layouts = preview_sheets([(200, 300)], (10, 10), 1, "nup", {"count": 16})
    x, y, width, height = layouts[0].slots[0].rect
    assert 0 < width < 10 and 0 < height < 10
    assert 0 <= x < x + width <= 10
    assert 0 <= y < y + height <= 10
