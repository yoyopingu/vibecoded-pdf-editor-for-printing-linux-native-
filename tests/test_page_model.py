"""Page order and source identity must survive independent page edits."""
from tools.viewer.model import PageModel, _parse_positions, _positions_to_str


def test_reorder_copy_rotate_and_delete_keep_page_sources_independent():
    model = PageModel(4)
    model.foreign_src[1] = ('other.pdf', 7)
    model.selected = {1, 3}
    model.move_selection(0)
    assert model.order == [1, 3, 0, 2]

    copies = model.copy_selected()
    model.order.extend(copies)
    assert [model.page_source(uid, 'base.pdf') for uid in copies] == [
        ('other.pdf', 7), ('base.pdf', 3)]
    model.selected = {copies[0]}
    model.rotate_selected(90)
    assert model.get_rotation(copies[0]) == 90
    assert model.get_rotation(1) == 0
    model.delete_selected()
    assert model.order == [1, 3, 0, 2, copies[1]]
    assert copies[0] not in model.src and copies[0] not in model.foreign_src
    assert model.page_source(1, 'base.pdf') == ('other.pdf', 7)


def test_page_ranges_clamp_and_round_trip_visible_positions():
    positions = [0, 1, 3, 6, 7, 8]
    assert _parse_positions(_positions_to_str([p + 1 for p in positions]), 9) == set(positions)
    assert _parse_positions('0-2, 8-999999999, nonsense', 9) == {0, 1, 7, 8}
