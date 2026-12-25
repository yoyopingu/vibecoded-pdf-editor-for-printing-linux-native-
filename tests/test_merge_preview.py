"""
Merge Preview.
"""
import os, tempfile
from PyQt6.QtWidgets import QLabel
from pypdf import PdfReader
from tools.viewer.model import PageModel
import tools.app as MAIN
from tests.support import FX, _TMP, _app, _pdfium_page_text, _settle, _spin, _wait_for, _dispose


def test_result_status_is_emitted_only_when_the_result_opens():
    from unittest.mock import patch
    from tools.app_state import AppState
    from tools.viewer.panel import PageViewerPanel

    viewer = PageViewerPanel()
    state = AppState.get()
    messages = []
    state.status_message.connect(messages.append)
    try:
        with patch('tools.viewer.panel.PdfTab', side_effect=ValueError('bad PDF')), \
             patch('tools.viewer.panel.QMessageBox.critical') as error:
            state.open_result('missing.pdf', 'Failed result')
        error.assert_called_once()
        assert not messages, 'failed result was reported as opened'
        state.open_result(FX['single'], 'Opened result')
        assert any('Opened result' in message for message in messages)
        assert viewer.tabs.count() == 1
    finally:
        state.status_message.disconnect(messages.append)
        _dispose(viewer)


def test_noop_file_moves_preserve_redo_history():
    from tools.viewer.merge import MergeOrderWidget

    widget = MergeOrderWidget([FX['single'], FX['normal'], FX['color']])
    try:
        grid = widget._grid
        grid._selected = {0}
        widget._move_down()
        changed = grid.get_paths()
        widget._undo()
        assert widget.history_state()[1]
        grid._selected = {0}
        widget._move_up()
        grid.handle_drop(0, 0)
        grid.handle_drop(0, 1)
        grid.handle_drop(-1, 0)
        grid._selected = {2}
        widget._move_down()
        assert widget.history_state()[1]
        widget._redo()
        assert grid.get_paths() == changed
    finally:
        _dispose(widget)


def test_file_grid_rejects_text_drags_from_other_sources():
    from types import SimpleNamespace
    from tools.viewer.merge import FileGrid

    grid = FileGrid([FX['single']])
    other = FileGrid([FX['normal']])
    try:
        mime = SimpleNamespace(hasText=lambda: True)
        event = lambda source: SimpleNamespace(source=lambda: source, mimeData=lambda: mime)
        assert grid._owns_drag(event(grid._cards[0]))
        assert not grid._owns_drag(event(other._cards[0]))
        assert not grid._owns_drag(event(None))
    finally:
        _dispose(grid)
        _dispose(other)


def test_deferred_page_focus_survives_viewer_destruction():
    from unittest.mock import patch
    from PyQt6 import sip
    from tools.viewer.panel import PageViewerPanel

    viewer = PageViewerPanel()
    with patch('tools.viewer.panel.QTimer.singleShot') as schedule:
        viewer.focus_page_view()
    callback = schedule.call_args.args[1]
    viewer.close()
    sip.delete(viewer)
    callback()


def _click(grid, pos, mod):
    from PyQt6.QtWidgets import QApplication as _QA
    orig = _QA.keyboardModifiers
    _QA.keyboardModifiers = staticmethod(lambda: mod)
    try:
        grid._on_click(pos)
    finally:
        _QA.keyboardModifiers = orig


def test_merge_card_uses_thumbnail_cached_after_it_was_built():
    from unittest.mock import patch
    from PyQt6.QtGui import QImage
    from tools.viewer.merge import FileGrid

    with patch('tools.viewer.merge.QTimer.singleShot'):
        grid = FileGrid([FX['single']])
    try:
        grid._cards[0]._pixmap = None
        image = QImage(12, 16, QImage.Format.Format_RGB32)
        image.fill(0xff00ff00)
        with patch('tools.viewer.merge._ThumbnailCache.get', return_value=image), \
             patch('tools.viewer.merge._render_queue.submit') as submit:
            grid._maybe_schedule(0, grid._thumb_gen)
        assert grid._cards[0].pixmap() is not None
        submit.assert_not_called()
    finally:
        _dispose(grid)


def test_merge_view_matches_manage_view():
    """The multi-file merge view is "Seiten verwalten" for files. Its cards and
    its selection behaviour must be the same — they used to be a separate
    implementation with single-select only, no zoom and boxed cards."""
    from PyQt6.QtCore import Qt as _Qt
    from tools.viewer.page_grid import PageGrid, CARD_W
    from tools.viewer.merge import FileGrid, MergeOrderWidget
    paths = [FX["normal"], FX["single"], FX["framed"], FX["mixed"]]
    model = PageModel(4)
    pgrid = PageGrid(model, FX["normal"])
    fgrid = FileGrid(paths)

    NONE  = _Qt.KeyboardModifier.NoModifier
    CTRL  = _Qt.KeyboardModifier.ControlModifier
    SHIFT = _Qt.KeyboardModifier.ShiftModifier
    for mod, pos in [(NONE, 0), (CTRL, 2), (CTRL, 2), (SHIFT, 3), (NONE, 1), (SHIFT, 3), (CTRL, 0)]:
        _click(pgrid, pos, mod); _click(fgrid, pos, mod)
        pages = {i for i, u in enumerate(model.order) if u in model.selected}
        assert pages == fgrid._selected, \
            f"after {mod}+click {pos}: pages {sorted(pages)} vs files {sorted(fgrid._selected)}"
    pgrid.select_all(); fgrid.select_all()
    assert len(fgrid._selected) == 4, "select all"
    pgrid.deselect_all(); fgrid.deselect_all()
    assert not fgrid._selected, "deselect all"

    # The two cards have to *look* the same, which used to be checked by
    # comparing their stylesheets. They have none now — both are painted by
    # page_grid.paint_card — so compare what the user actually sees: the card
    # rendered, with its caption blanked so only the frame and the well are
    # left. A stylesheet comparison would now pass on two empty strings.
    pc, fc = pgrid._cards[0], fgrid._cards[0]
    assert pc.size() == fc.size(), f"card size {pc.size()} vs {fc.size()}"

    def frame_of(card):
        from PyQt6.QtGui import QPixmap
        was, card._caption = card._caption, ""
        pm = QPixmap(card.size()); pm.fill(_Qt.GlobalColor.black)
        card.render(pm)
        card._caption = was
        return pm.toImage()

    for state in (False, True):
        pc.set_selected(state); fc.set_selected(state)
        _app.processEvents()
        assert frame_of(pc) == frame_of(fc), \
            f"the two cards are drawn differently when selected={state}"

    # zoom, like the page grid
    w0 = fgrid._card_w; fgrid.zoom_in()
    assert fgrid._card_w > w0 and fgrid._cards[0].width() == fgrid._card_w + 16
    fgrid.zoom_reset(); assert fgrid._card_w == CARD_W

    # the sidebar offers the same sections
    mw = MergeOrderWidget(paths)
    labels = {w.text() for w in mw.findChildren(QLabel) if w.objectName() == "sectionLabel"}
    for section in ("ANSICHT", "AUSWAHL", "REIHENFOLGE", "OPERATIONEN"):
        assert any(section in l for l in labels), f"{section} missing from the merge sidebar"
    assert hasattr(mw, "sel_edit") and hasattr(mw, "status")


def test_merge_view_reorders_and_removes():
    from tools.viewer.merge import MergeOrderWidget
    paths = [FX["normal"], FX["single"], FX["framed"], FX["mixed"]]
    mw = MergeOrderWidget(paths); g = mw._grid
    g._selected = {0, 1}; g._last_selected = 0
    g.move_down()
    assert g.get_paths()[:3] == [paths[2], paths[0], paths[1]], "move down"
    assert g._selected == {1, 2}, "selection must follow the move"
    g.move_up()
    assert g.get_paths()[0] == paths[0], "move up"
    # dragging one card of a multi-selection moves the whole selection.
    # Hold the widget, not just its grid: nothing else keeps a merge view alive
    # (the theme registry only weakrefs it), so dropping it here let the garbage
    # collector delete the labels the grid's order_changed signal writes to.
    mw2 = MergeOrderWidget(paths); g2 = mw2._grid
    g2._selected = {0, 1}; g2._last_selected = 0
    g2.handle_drop(0, 3, multi=True)
    assert g2.get_paths() == [paths[2], paths[0], paths[1], paths[3]], g2.get_paths()
    # selection field parses ranges like the page manager
    mw.sel_edit.setText("1, 3-4"); mw._apply_sel_edit()
    assert g._selected == {0, 2, 3} and mw.sel_edit.text() == "1, 3-4"
    g._selected = {3}; g.remove_selected()
    assert len(g.get_paths()) == 3 and paths[3] not in g.get_paths()


def test_merge_tab_end_to_end():
    """Open the merge tab, reorder, confirm — the result must be one PDF in the
    order shown, replacing the merge tab."""
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget
    paths = [FX["normal"], FX["single"], FX["framed"]]      # 5 + 1 + 1 pages
    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    vp.show_merge_tab(paths)
    assert _wait_for(lambda: isinstance(vp.tabs.currentWidget(), MergeOrderWidget)), \
        "merge tab did not open"
    w = vp.tabs.currentWidget()
    assert isinstance(w, MergeOrderWidget), "merge tab did not open"
    w._grid._selected = {2}; w._grid._last_selected = 2
    w._grid.move_up(); w._grid.move_up()
    assert w._grid.get_paths()[0] == FX["framed"], "reorder did not stick"
    w._confirm()
    assert _wait_for(lambda: vp.tabs.count() and not isinstance(
        vp.tabs.currentWidget(), MergeOrderWidget), timeout=10.0), \
        "merge never completed"
    cur = vp.tabs.currentWidget()
    assert not isinstance(cur, MergeOrderWidget), "merge never completed"
    out = getattr(cur, "pdf_path", None)
    assert out and os.path.isfile(out), "no merged file"
    assert len(PdfReader(out).pages) == 7, f"{len(PdfReader(out).pages)} pages, expected 7"
    _dispose(vp)


def test_merge_keeps_form_fields_from_each_document():
    from reportlab.pdfgen import canvas
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        paths = []
        for name, value in (('customer', 'Alice'), ('order', '123')):
            path = os.path.join(root, name + '.pdf')
            document = canvas.Canvas(path)
            document.acroForm.textfield(name=name, value=value, x=40, y=700,
                                        width=120, height=20)
            document.showPage()
            document.save()
            paths.append(path)
        viewer = PageViewerPanel()
        viewer.resize(900, 600)
        viewer.show()
        try:
            viewer.show_merge_tab(paths)
            widget = viewer.tabs.currentWidget()
            assert isinstance(widget, MergeOrderWidget)
            widget._confirm()
            assert _wait_for(lambda: viewer.tabs.count() and not isinstance(
                viewer.tabs.currentWidget(), MergeOrderWidget), timeout=10.0)
            result = PdfReader(viewer.tabs.currentWidget().pdf_path)
            fields = result.get_fields()
            assert fields['customer'].get('/V') == 'Alice'
            assert fields['order'].get('/V') == '123'
            assert len(result.pages) == 2
            result.close()
        finally:
            _dispose(viewer)


def test_merge_refuses_ambiguous_form_field_names():
    import pikepdf
    from reportlab.pdfgen import canvas
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        paths = []
        for index in range(2):
            path = os.path.join(root, f'form{index}.pdf')
            document = canvas.Canvas(path)
            document.acroForm.textfield(name='customer', value=str(index),
                                        x=40, y=700, width=120, height=20)
            document.showPage()
            document.save()
            # Different mapping names make get_fields() look distinct even
            # though the underlying PDF field name still collides.
            with pikepdf.open(path, allow_overwriting_input=True) as pdf:
                pdf.Root.AcroForm.Fields[0]['/TM'] = pikepdf.String(f'mapped{index}')
                pdf.save(path)
            paths.append(path)
        viewer = PageViewerPanel()
        viewer.resize(900, 600)
        viewer.show()
        try:
            viewer.show_merge_tab(paths)
            widget = viewer.tabs.currentWidget()
            widget._confirm()
            assert _wait_for(lambda: 'customer' in viewer._viewer_info.text(), timeout=10.0)
            assert isinstance(viewer.tabs.currentWidget(), MergeOrderWidget)
            assert not widget._busy
            assert all(os.path.exists(path) for path in paths)
        finally:
            _dispose(viewer)


def _open_in_manage(path):
    """Open `path` in a viewer panel and switch it into the page manager.
    Returns (viewer, tab, manage_panel)."""
    from tools.viewer.panel import PageViewerPanel
    vp = PageViewerPanel(); vp.resize(1000, 700); vp.show()
    vp.open_file(path)
    assert _wait_for(lambda: vp.tabs.count() and
                     vp.tabs.currentWidget().single._last_pm is not None), \
        "source preview did not render"
    tab = vp.tabs.currentWidget()
    vp._toggle_manage()
    assert _wait_for(tab.in_manage_mode), "page manager did not open"
    panel = tab._manage_panel
    assert panel is not None and tab.in_manage_mode(), "page manager did not open"
    return vp, tab, panel


def test_inserted_blank_page_renders_in_the_preview():
    """The single-page viewer must resolve an inserted blank's model source.

    Resolving it against the original file alone used to show a render-failed
    fallback with bogus dimensions."""
    vp, tab, panel = _open_in_manage(FX["normal"])          # 5 pages
    before = len(tab.model.order)
    tab.model.selected = {tab.model.order[1]}
    panel._insert_blank()
    assert _wait_for(lambda: len(tab.model.order) == before + 1), \
        "blank page was not inserted"
    assert len(tab.model.order) == before + 1, panel.status.text()
    assert tab.pdf_path == panel.pdf_path == FX["normal"]
    blank_uid = tab.model.order[2]
    assert tab.model.page_source(blank_uid, tab.pdf_path)[0] != tab.pdf_path

    vp._toggle_manage()                                      # back to preview
    assert _wait_for(lambda: not tab.in_manage_mode()), \
        "preview did not return"
    sv = tab.single
    sv._current = 2                                          # the blank
    sv._render()
    assert _wait_for(lambda: sv._page_w_pt > 0 and sv._render_task is None), \
        "blank page preview did not render"
    assert sv._page_w_pt > 0 and sv._page_h_pt > 0, \
        f"preview has no page size ({sv._page_w_pt}x{sv._page_h_pt}) — render failed"
    # A4-ish, like the page it was inserted after — not a fallback of any size
    assert 500 < sv._page_w_pt < 700 and 700 < sv._page_h_pt < 950, \
        f"blank page is {sv._page_w_pt}x{sv._page_h_pt} pt"
    img = sv._last_pm.toImage()
    mid = img.pixel(img.width()//2, img.height()//2)
    assert (mid & 0xFFFFFF) == 0xFFFFFF, \
        f"blank page is not white (got {hex(mid)}) — this is the fallback fill"
    _dispose(vp)


def test_save_as_honours_the_page_selection():
    """Ctrl+Shift+S with pages picked in the manager saves those pages, not the
    whole document. A selection left over from an earlier visit must not
    truncate a normal Save As, and a full Save As must re-base the model onto
    the file it just wrote."""
    from PyQt6.QtWidgets import QFileDialog
    out_dir = tempfile.mkdtemp(dir=_TMP)
    def _pick(path):
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (path, ""))

    vp, tab, panel = _open_in_manage(FX["normal"])           # 5 pages
    assert tab.in_manage_mode()
    picked = [tab.model.order[1], tab.model.order[3]]
    tab.model.selected = set(picked)
    sel = os.path.join(out_dir, "sel.pdf")
    _pick(sel); vp._save_as_current()
    assert _wait_for(lambda: os.path.isfile(sel)), "selection was not saved"
    assert len(PdfReader(sel, strict=False).pages) == 2, \
        f"{len(PdfReader(sel).pages)} pages saved, expected the 2 picked"
    assert tab.pdf_path == FX["normal"], \
        "an export of part of the document must not retarget the tab"

    # Leaving the manager makes the stale selection irrelevant again.
    vp._toggle_manage()
    assert _wait_for(lambda: not tab.in_manage_mode()), "manager did not close"
    assert not tab.in_manage_mode()
    tab.model.order = list(reversed(tab.model.order))   # reorder, so a stale
    full = os.path.join(out_dir, "full.pdf")            # index mapping shows up
    _pick(full); vp._save_as_current()
    assert _wait_for(lambda: os.path.isfile(full)), "full document was not saved"
    assert len(PdfReader(full, strict=False).pages) == 5, \
        "a stale selection truncated an ordinary Save As"
    assert tab.pdf_path == full, "Save As did not retarget the tab"

    # The model must resolve to exactly what is in the file it now points at.
    on_disk = _pdfium_page_text(full)
    resolved = []
    for uid in tab.model.order:
        p, o = tab.model.page_source(uid, tab.pdf_path)
        resolved.append(_pdfium_page_text(p)[o])
    assert resolved == on_disk, f"model {resolved} vs file {on_disk} after Save As"
    assert resolved == list(reversed(["PAGE 1", "PAGE 2", "PAGE 3", "PAGE 4", "PAGE 5"])), \
        resolved
    _dispose(vp)


def test_drop_marker_is_a_slim_page_slot():
    """The drag-drop indicator is a slim rounded slot the height of a page card,
    not the barbed line that used to read as a crooked arrow. Measured by
    diffing a render with and without the marker, so only the marker's own
    pixels are inspected."""
    from tools.viewer.page_grid import PageGrid, CARD_H
    from tools.viewer.model import PageModel as _PM
    grid = PageGrid(_PM(6), FX["normal"])
    grid.resize(700, 500); grid.show()
    # The screenshot diff must not include thumbnails arriving between shots.
    assert _wait_for(lambda: grid._cards and all(
        card.pixmap() is not None for card in grid._cards
        if card is not None and card.isVisible())), \
        "page thumbnails never settled"

    def _shot():
        return grid.grab().toImage()
    plain = _shot()
    grid._drop_indicator = 3
    grid.update(); _app.processEvents()
    marked = _shot()

    rows = {}
    for y in range(min(plain.height(), marked.height())):
        xs = [x for x in range(min(plain.width(), marked.width()))
              if plain.pixel(x, y) != marked.pixel(x, y)]
        if xs:
            rows[y] = (min(xs), max(xs))
    assert rows, "the drop marker painted nothing"

    ys = sorted(rows)
    height = ys[-1] - ys[0] + 1
    widths = [hi - lo + 1 for lo, hi in rows.values()]
    # Slim: a narrow slot, not a full card and not a 3px hairline
    assert 5 <= max(widths) <= 24, f"marker is {max(widths)}px across"
    # Page-shaped: as tall as the card it slots beside
    assert abs(height - CARD_H) <= 16, f"marker is {height}px tall, card is {CARD_H}"
    # Blob, not arrow: no flaring barbs — the width stays even down its length
    core = [w for y, w in zip(ys, (rows[y][1] - rows[y][0] + 1 for y in ys))
            if ys[0] + 3 <= y <= ys[-1] - 3]
    assert core and max(core) - min(core) <= 3, \
        f"width varies {min(core)}..{max(core)} along the marker — that is an arrow"
    # And it is the accent colour
    y_mid = ys[len(ys)//2]; lo, hi = rows[y_mid]
    px = marked.pixel((lo + hi)//2, y_mid)
    r, g, b = (px >> 16) & 0xFF, (px >> 8) & 0xFF, px & 0xFF
    assert b > r and b > 100, f"marker colour {hex(px)} is not blue"


def test_several_files_go_straight_to_the_preview():
    """Picking several files must land in the sort/merge preview with no modal
    chooser in front of it, and the preview must offer both actions. The
    chooser was removed because clicking its merge button faster than the
    preview could be built queued the click and opened one preview per click."""
    from PyQt6.QtWidgets import QDialog
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget
    import tools.multi_open as MO
    assert not hasattr(MO, "MultiOpenDialog"), "the modal chooser is back"

    class FakeWindow:
        def __init__(self, vp): self.viewer = vp
        def _switch(self, idx): pass
    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    paths = [FX["normal"], FX["single"], FX["framed"]]
    MAIN.MainWindow._open_multi(FakeWindow(vp), paths)
    _app.processEvents()

    assert not [w for w in _app.topLevelWidgets()
                if isinstance(w, QDialog) and w.isVisible()], "a popup appeared"
    w = vp.tabs.currentWidget()
    assert isinstance(w, MergeOrderWidget), "the preview did not open"
    assert w._grid.get_paths() == paths
    assert "Zusammenfuehren" in w._btn_go.text() and w._btn_go.isEnabled()
    assert "Einzeln" in w._btn_single.text() and w._btn_single.isEnabled()

    # a repeat request for the same files raises that tab, it does not stack
    for _ in range(4):
        MAIN.MainWindow._open_multi(FakeWindow(vp), paths)
    _app.processEvents()
    previews = [vp.tabs.widget(i) for i in range(vp.tabs.count())
                if isinstance(vp.tabs.widget(i), MergeOrderWidget)]
    assert len(previews) == 1, f"{len(previews)} preview tabs, expected 1"

    # a single file still bypasses the preview entirely
    MAIN.MainWindow._open_multi(FakeWindow(vp), [FX["color"]])
    _app.processEvents()
    assert getattr(vp.tabs.currentWidget(), "pdf_path", None) == FX["color"]
    _dispose(vp)


def test_tab_bar_split_and_later_file_manager_delivery_follow_focus():
    """A dragged subset becomes its own merge job; later launches join whichever
    merge tab is active, even when the forwarded batch contains one file."""
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget

    class FakeWindow:
        open_paths = MAIN.MainWindow.open_paths
        _open_forwarded = MAIN.MainWindow._open_forwarded
        def __init__(self, viewer): self.viewer = viewer
        def _raise_to_front(self, activation_token=""): pass
        def _switch(self, idx): pass
        def _open_multi(self, paths): self.viewer.show_merge_tab(paths)

    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    first = vp.show_merge_tab([FX["normal"], FX["single"], FX["framed"]])
    first._grid._selected = {0, 2}
    first._grid._update_selection()
    assert vp.tabs.tabBar().acceptDrops()
    assert vp._drop_card_on_tab_bar(first._grid._cards[0])
    second = vp.tabs.currentWidget()
    assert isinstance(second, MergeOrderWidget) and second is not first
    assert first._grid.get_paths() == [FX["single"]]
    assert second._grid.get_paths() == [FX["normal"], FX["framed"]]
    assert first._history, "splitting must be undoable in the source tab"

    win = FakeWindow(vp)
    win.open_paths([FX["mixed"]])
    _spin(10, 0.0)
    assert second._grid.get_paths() == [FX["normal"], FX["framed"], FX["mixed"]]
    assert first._grid.get_paths() == [FX["single"]]
    vp.tabs.setCurrentWidget(first)
    win.open_paths([FX["color"], FX["image"]])
    _spin(10, 0.0)
    assert first._grid.get_paths() == [FX["single"], FX["color"], FX["image"]]
    assert second._grid.get_paths() == [FX["normal"], FX["framed"], FX["mixed"]]
    second._grid.select_all()
    assert vp._drop_card_on_tab_bar(second._grid._cards[0])
    assert vp.tabs.indexOf(second) == -1, "an emptied merge tab must close"
    assert vp.tabs.currentWidget()._grid.get_paths() == \
        [FX["normal"], FX["framed"], FX["mixed"]]
    _dispose(vp)


def test_file_card_drop_keeps_source_if_any_file_disappears_or_open_fails():
    import shutil
    from tools.viewer.panel import PageViewerPanel

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        present = os.path.join(folder, 'present.pdf')
        missing = os.path.join(folder, 'missing.pdf')
        shutil.copyfile(FX['normal'], present)
        shutil.copyfile(FX['single'], missing)
        viewer = PageViewerPanel()
        viewer.resize(900, 600)
        viewer.show()
        try:
            source = viewer.show_merge_tab([present, missing])
            source._grid._selected = {0, 1}
            source._grid._update_selection()
            os.unlink(missing)
            assert not viewer._drop_card_on_tab_bar(source._grid._cards[0])
            assert source._grid.get_paths() == [present, missing]
            assert viewer.tabs.count() == 1 and not source._history

            real_open = viewer.show_merge_tab
            viewer.show_merge_tab = lambda *args, **kwargs: None
            try:
                assert not viewer._drop_card_on_tab_bar(source._grid._cards[0])
                assert source._grid.get_paths() == [present, missing]
                assert not source._history
            finally:
                viewer.show_merge_tab = real_open
        finally:
            _dispose(viewer)


def test_page_manager_tab_bar_drop_opens_selected_pages_as_pdf():
    """The new tab gets the selected live pages in view order, and the source
    loses them only after the destination was opened successfully."""
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.tab import PdfTab

    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    vp.open_file(FX["normal"])
    tab = vp.tabs.currentWidget()
    vp._toggle_manage()
    assert vp._manage_tab is not None
    grid = tab._manage_panel.grid
    first, third = tab.model.order[0], tab.model.order[2]
    tab.model.order = [third, tab.model.order[1], first] + tab.model.order[3:]
    tab.model.selected = {first, third}
    tab.model.rotations[third] = 90
    grid._rebuild()
    original_order = list(tab.model.order)

    assert vp._drop_card_on_tab_bar(grid._cards[0])
    result = vp.tabs.currentWidget()
    assert isinstance(result, PdfTab) and result is not tab
    pages = PdfReader(result.pdf_path).pages
    source = PdfReader(FX["normal"]).pages
    assert len(pages) == 2
    assert [p.extract_text() for p in pages] == [source[2].extract_text(),
                                                source[0].extract_text()]
    assert pages[0].get("/Rotate") == 90
    assert tab.model.order == [u for u in original_order if u not in {first, third}]
    assert not tab.model.selected
    assert tab._manage_panel._history, "moving pages must be undoable"
    assert vp._manage_tab is None, "switching tabs must exit manage layout"
    _dispose(vp)


def test_page_tab_drop_keeps_source_if_destination_cannot_open():
    """A failed destination must not silently remove the only copy of pages."""
    from tools.viewer.panel import PageViewerPanel

    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    vp.open_file(FX["normal"])
    tab = vp.tabs.currentWidget()
    vp._toggle_manage()
    uid = tab.model.order[1]
    tab.model.selected = {uid}
    before = list(tab.model.order)
    real_open = vp._open_result_tab
    vp._open_result_tab = lambda path, title, **kwargs: None
    try:
        assert not vp._drop_card_on_tab_bar(tab._manage_panel.grid._cards[1])
    finally:
        vp._open_result_tab = real_open
    assert tab.model.order == before and tab.model.selected == {uid}
    assert vp.tabs.count() == 1
    _dispose(vp)


def test_moving_all_pages_closes_the_empty_source_tab():
    """A PDF tab with no live pages cannot remain as a broken viewer tab."""
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.tab import PdfTab

    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    vp.open_file(FX["single"])
    source_tab = vp.tabs.currentWidget()
    vp._toggle_manage()
    grid = source_tab._manage_panel.grid
    grid.select_all()
    assert vp._drop_card_on_tab_bar(grid._cards[0])
    assert vp.tabs.indexOf(source_tab) == -1
    assert vp.tabs.count() == 1
    assert isinstance(vp.tabs.currentWidget(), PdfTab)
    assert len(PdfReader(vp.tabs.currentWidget().pdf_path).pages) == 1
    _dispose(vp)


def test_blank_tab_strip_accepts_file_card_drop():
    """The unoccupied strip accepts drops beyond the document tabs."""
    from PyQt6.QtCore import QEvent, QPointF
    from tools.viewer.panel import PageViewerPanel

    vp = PageViewerPanel(); vp.resize(1000, 600); vp.show()
    w = vp.show_merge_tab([FX["normal"], FX["single"]])
    _spin(10, 0.0)
    bar, tabs = vp.tabs.tabBar(), vp.tabs
    assert tabs.acceptDrops()
    point = QPointF(tabs.width() - 10, bar.geometry().center().y())
    assert point.x() > bar.geometry().right(), "fixture has no blank tab strip"

    class DragEvent:
        def __init__(self, kind):
            self.kind = kind
            self.accepted = False
        def type(self): return self.kind
        def source(self): return w._grid._cards[0]
        def position(self): return point
        def acceptProposedAction(self): self.accepted = True
        def ignore(self): self.accepted = False

    for kind in (QEvent.Type.DragEnter, QEvent.Type.DragMove,
                 QEvent.Type.Drop):
        event = DragEvent(kind)
        assert vp.eventFilter(tabs, event) and event.accepted
    assert tabs.count() == 2
    assert w._grid.get_paths() == [FX["single"]]
    _dispose(vp)


def test_blank_tab_strip_accepts_page_card_drop():
    """The same blank target moves pages, not just whole files."""
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from tools.viewer.panel import PageViewerPanel

    vp = PageViewerPanel(); vp.resize(1000, 600); vp.show()
    vp.open_file(FX["normal"])
    source_tab = vp.tabs.currentWidget()
    vp._toggle_manage()
    _spin(10, 0.0)
    uid = source_tab.model.order[0]
    source_tab.model.selected = {uid}
    card = source_tab._manage_panel.grid._cards[0]
    tabs, bar = vp.tabs, vp.tabs.tabBar()
    point = QPointF(tabs.width() - 10, bar.geometry().center().y())
    assert point.x() > bar.geometry().right(), "fixture has no blank tab strip"

    class DropEvent:
        accepted = False
        def type(self): return QEvent.Type.Drop
        def source(self): return card
        def position(self): return point
        def modifiers(self): return Qt.KeyboardModifier.NoModifier
        def setDropAction(self, action): self.action = action
        def accept(self): self.accepted = True
        def ignore(self): self.accepted = False

    event = DropEvent()
    assert vp.eventFilter(tabs, event) and event.accepted
    assert event.action == Qt.DropAction.MoveAction
    assert uid not in source_tab.model.order
    assert tabs.count() == 2
    _dispose(vp)


def test_drag_preview_tracks_the_pointer_and_inserts_at_the_marked_slot():
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from tools.i18n import tr
    from tools.viewer.panel import PageViewerPanel

    vp = PageViewerPanel()
    try:
        vp.resize(1000, 600)
        vp.show()
        vp.open_file(FX["normal"])
        vp.open_file(FX["single"])
        tabs, bar = vp.tabs, vp.tabs.tabBar()
        first, second = tabs.widget(0), tabs.widget(1)
        tabs.setCurrentWidget(first)
        vp._toggle_manage()
        first.model.selected = set(first.model.order[:2])
        card = first._manage_panel.grid._cards[0]
        _app.processEvents()
        preview = tabs._drop_preview

        class DragEvent:
            def __init__(self, kind, x, ctrl):
                self.kind = kind
                self.x = x
                self.ctrl = ctrl
                self.accepted = False

            def type(self): return self.kind
            def source(self): return card
            def position(self): return QPointF(self.x, bar.height() / 2)
            def modifiers(self):
                return (Qt.KeyboardModifier.ControlModifier if self.ctrl
                        else Qt.KeyboardModifier.NoModifier)
            def setDropAction(self, action): self.action = action
            def accept(self): self.accepted = True
            def ignore(self): self.accepted = False

        def drag(kind, x, ctrl=False):
            event = DragEvent(kind, x, ctrl)
            assert vp.eventFilter(bar, event) and event.accepted
            return event.action

        drag(QEvent.Type.DragEnter, 5)
        assert preview.isVisible()
        assert _wait_for(lambda: preview._opacity > 0.9)
        assert preview._marker == tabs.drop_position(5)[1]
        assert "2" in preview._label
        vp.eventFilter(bar, QEvent(QEvent.Type.DragLeave))
        assert _wait_for(preview.isHidden)
        assert tabs.count() == 2 and len(first.model.order) == 5

        between = bar.tabRect(1).left() + 8
        drag(QEvent.Type.DragEnter, 5)
        assert drag(QEvent.Type.DragMove, between, ctrl=True) == Qt.DropAction.CopyAction
        assert preview._label == tr("Kopieren: {p0}").format(
            p0=tr("{p0} Seiten").format(p0=2))
        assert preview._x == between and preview._marker == bar.tabRect(1).left()
        assert drag(QEvent.Type.DragMove, between) == Qt.DropAction.MoveAction
        assert _wait_for(lambda: preview._opacity > 0.9)
        before = list(first.model.order)
        first.model.rotations[before[0]] = 90
        history_before = list(first._manage_panel._history)
        # Ctrl is pressed again at release, so the drop itself must copy.
        assert drag(QEvent.Type.Drop, between, ctrl=True) == Qt.DropAction.CopyAction
        result = tabs.currentWidget()
        assert tabs.widget(0) is first and tabs.widget(1) is result and tabs.widget(2) is second
        assert first.model.order == before and first.model.selected == set(before[:2])
        assert first._manage_panel._history == history_before
        with PdfReader(result.pdf_path) as copied, PdfReader(first.pdf_path) as source:
            assert [page.extract_text() for page in copied.pages] == [
                page.extract_text() for page in source.pages[:2]]
            assert copied.pages[0].rotation == 90
        assert preview.isHidden() or preview._dock is not None
        assert _wait_for(preview.isHidden)
    finally:
        vp.close()
        _dispose(vp)
        _app.processEvents()


def test_middle_click_closes_the_clicked_tab_and_keeps_the_active_document():
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from tools.viewer.panel import PageViewerPanel

    vp = PageViewerPanel()
    try:
        vp.show()
        vp.open_file(FX["normal"])
        vp.open_file(FX["single"])
        active = vp.tabs.currentWidget()
        bar = vp.tabs.tabBar()
        _app.processEvents()
        QTest.mouseClick(bar, Qt.MouseButton.MiddleButton, pos=bar.tabRect(0).center())
        assert vp.tabs.count() == 1 and vp.tabs.currentWidget() is active
    finally:
        vp.close()
        _dispose(vp)
        _app.processEvents()


def test_preview_opens_files_separately():
    """"Einzeln oeffnen" converts the same way the merge does, but gives every
    file its own tab."""
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget
    from tools.viewer.tab import PdfTab
    paths = [FX["normal"], FX["single"], FX["image"]]   # 5 + 1 + 1(converted)
    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    vp.show_merge_tab(paths)
    _app.processEvents()
    w = vp.tabs.currentWidget()
    w._do_open_separately()
    assert _settle(vp, lambda: not any(isinstance(vp.tabs.widget(i), MergeOrderWidget)
                                       for i in range(vp.tabs.count()))), \
        "open-separately never finished"
    opened = [vp.tabs.widget(i).pdf_path for i in range(vp.tabs.count())
              if isinstance(vp.tabs.widget(i), PdfTab)]
    assert len(opened) == 3, f"{len(opened)} tabs, expected 3"
    assert opened[0] == FX["normal"] and opened[1] == FX["single"]
    assert opened[2].endswith(".pdf") and os.path.isfile(opened[2]), \
        "the image was not converted"
    for p in opened:
        assert len(PdfReader(p, strict=False).pages) >= 1
    _dispose(vp)


def _send_key(target, key, mods=None):
    """Deliver a key the way a real press arrives: ShortcutOverride first, so
    app-level filters and focused widgets get their say."""
    from PyQt6.QtCore import Qt as _Qt, QEvent as _QE
    from PyQt6.QtGui import QKeyEvent
    mods = mods if mods is not None else _Qt.KeyboardModifier.NoModifier
    for t in (_QE.Type.ShortcutOverride, _QE.Type.KeyPress, _QE.Type.KeyRelease):
        _app.sendEvent(target, QKeyEvent(t, key, mods))
    _spin(5, 0.0)


def test_open_dialogs_offer_every_supported_format():
    """The Datei menu filtered to *.pdf while the viewer happily converts images
    and Office documents on open, so the picker hid files the app can handle.
    Every open path now draws from one list."""
    from tools.multi_open import (file_dialog_filter, ALL_EXTS, IMAGE_EXTS,
                                  OFFICE_EXTS, classify)
    flt = file_dialog_filter()
    first = flt.split(";;")[0]
    for ext in ALL_EXTS:
        assert "*" + ext in first, f"{ext} missing from the dialog filter"
        assert classify("x" + ext), f"{ext} is offered but classify() rejects it"
    # formats verified against the actual converters on this machine
    for ext in (".gif", ".webp", ".png", ".jpg", ".tif", ".bmp"):
        assert ext in IMAGE_EXTS, f"{ext} should be a supported image"
    for ext in (".txt", ".csv", ".html", ".svg", ".docx", ".odt"):
        assert ext in OFFICE_EXTS, f"{ext} should be LibreOffice-convertible"
    assert "(*)" in flt, "no all-files escape hatch"

    # The Datei menu must hand that same filter to the picker. Captured from the
    # real call rather than read out of the source, so a second hard-coded
    # filter creeping back in is caught.
    from PyQt6.QtWidgets import QFileDialog
    seen = []
    orig_one, orig_many = QFileDialog.getOpenFileName, QFileDialog.getOpenFileNames
    QFileDialog.getOpenFileName  = staticmethod(lambda *a, **k: (seen.append(a[3]), ("", ""))[1])
    QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: (seen.append(a[3]), ([], ""))[1])
    try:
        class _W:
            _switch = lambda self, i: None
            viewer  = None
        MAIN.MainWindow._open_dialog(_W())
        MAIN.MainWindow._open_multi_dialog(_W())
    finally:
        QFileDialog.getOpenFileName, QFileDialog.getOpenFileNames = orig_one, orig_many
    assert len(seen) == 2, "the menu actions did not open a picker"
    for used in seen:
        for ext in (".png", ".docx", ".txt", ".gif"):
            assert "*" + ext in used, \
                f"the Datei menu picker hides {ext} — filter was {used[:80]!r}"


def test_opening_a_bad_file_reports_instead_of_crashing():
    """Every one of these used to end in an unhandled exception inside a Qt slot
    — which aborts the process — or, for a corrupt PDF, in a blank tab with no
    model and no explanation."""
    from PyQt6.QtWidgets import QMessageBox, QFileDialog
    from PyQt6.QtCore import QSettings
    from tools.viewer.panel import PageViewerPanel
    said = []
    orig_w, orig_c = QMessageBox.warning, QMessageBox.critical
    QMessageBox.warning  = staticmethod(lambda *a, **k: said.append(a[1]))
    QMessageBox.critical = staticmethod(lambda *a, **k: said.append(a[1]))
    tmp = tempfile.mkdtemp(dir=_TMP)
    try:
        vp = PageViewerPanel(); vp.resize(800, 600); vp.show()

        cases = []
        missing = os.path.join(tmp, "gone.pdf")
        cases.append(("missing file", missing))
        odd = os.path.join(tmp, "notes.xyz"); open(odd, "w").write("hi")
        cases.append(("unknown extension", odd))
        broken = os.path.join(tmp, "broken.pdf")
        open(broken, "wb").write(b"%PDF-1.4 truncated, not a real pdf")
        cases.append(("corrupt pdf", broken))

        for label, path in cases:
            before = len(said)
            vp.open_file(path)
            assert _wait_for(lambda: len(said) > before), \
                f"{label}: opened with no message at all"
        assert vp.tabs.count() == 0, \
            f"{vp.tabs.count()} tab(s) opened for files that cannot be read"

        # A locked file is a question, not a failure: it asks for the password
        # and opens nothing if the question is declined.
        import tools.pdf_access as ACCESS
        real_ask = ACCESS.ask_password
        ACCESS.ask_password = lambda path, parent=None: None      # cancelled
        try:
            vp.open_file(FX["encrypted"])
            _app.processEvents()
        finally:
            ACCESS.ask_password = real_ask
        assert vp.tabs.count() == 0, "a cancelled password prompt opened a tab"

        # a failed open must not become the file reopened at next startup
        s = QSettings("Folio", "Folio")
        s.setValue("general/last_file", "SENTINEL")
        vp.open_file(broken); _app.processEvents()
        assert s.value("general/last_file") == "SENTINEL", \
            "a file that failed to open was remembered for next startup"
        _dispose(vp)
    finally:
        QMessageBox.warning, QMessageBox.critical = orig_w, orig_c


def test_merge_preview_hides_the_app_sidebar():
    """The preview brings its own sidebar. The app's tool nav must step aside
    while it is up — the two used to stack, and the left one offered tools that
    do not apply here. It has to come back when the preview closes."""
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget
    vp = PageViewerPanel(); vp.resize(1000, 700); vp.show()
    shown = []
    vp.hide_sidebar = lambda: shown.append(False)
    vp.show_sidebar = lambda: shown.append(True)

    vp.show_merge_tab([FX["normal"], FX["single"]])
    assert _wait_for(lambda: shown and shown[-1] is False), \
        "sidebar not hidden for merge preview"
    assert isinstance(vp.tabs.currentWidget(), MergeOrderWidget)
    assert shown and shown[-1] is False, f"sidebar not hidden ({shown})"

    vp.tabs.currentWidget()._do_cancel()
    assert _wait_for(lambda: shown and shown[-1] is True), \
        "sidebar not restored after cancel"
    assert shown[-1] is True, f"sidebar not restored after cancel ({shown})"

    # …and it stays away only for that tab
    vp.open_file(FX["normal"])
    assert _wait_for(lambda: vp.tabs.count() == 1), "PDF tab did not open"
    vp.show_merge_tab([FX["single"], FX["framed"]])
    assert _wait_for(lambda: shown and shown[-1] is False), \
        "sidebar not hidden for second preview"
    assert shown[-1] is False, "sidebar not hidden for a second preview"
    vp.tabs.setCurrentIndex(0)
    assert _wait_for(lambda: shown and shown[-1] is True), \
        "sidebar not restored on PDF tab"
    assert shown[-1] is True, "sidebar not restored when switching to a PDF tab"
    _dispose(vp)


def test_merge_preview_thumbnails_behave_like_the_page_manager():
    """The file grid is the page grid for files, so the same gestures apply:
    clicking empty space clears the selection, and the drop marker rises through
    the row without bouncing as the cursor passes the last thumbnail."""
    from PyQt6.QtCore import Qt as _Qt, QPoint, QPointF, QEvent as _QE
    from PyQt6.QtGui import QMouseEvent
    from tools.viewer.merge import MergeOrderWidget
    from tools.viewer.page_grid import MARGIN, GAP
    paths = [FX["normal"], FX["single"], FX["framed"], FX["mixed"]]
    w = MergeOrderWidget(paths); w.resize(1250, 650); w.show()
    _app.processEvents()
    g = w._grid

    # clicking empty background unpicks
    g._selected = {0, 2}; g._update_selection()
    empty = QPointF(g.width() - 25, g.height() - 25)
    for t in (_QE.Type.MouseButtonPress, _QE.Type.MouseButtonRelease):
        _app.sendEvent(g, QMouseEvent(t, empty, empty, _Qt.MouseButton.LeftButton,
                                      _Qt.MouseButton.LeftButton,
                                      _Qt.KeyboardModifier.NoModifier))
    _spin(5, 0.0)
    assert not g._selected, f"clicking empty space left {sorted(g._selected)} picked"

    # Drop position never goes backwards as the cursor sweeps across the last
    # row. Larger monitor-sized cards may wrap the four files to two rows.
    n = len(g.get_paths())
    cell_w = g._card_w + 16 + GAP
    cell_h = g._card_h + 28 + GAP
    last_row = (n - 1) // g._per_row()
    seq = [g._pos_from_point(QPoint(x, MARGIN + last_row * cell_h + 10))
           for x in range(MARGIN, MARGIN + int((n + 2) * cell_w), 7)]
    assert seq == sorted(seq), f"drop position bounces: {seq}"
    assert seq[-1] == n, f"sweeping past the end gives {seq[-1]}, expected {n}"
    assert max(seq) <= n, f"drop position {max(seq)} exceeds {n} files"


def test_merge_preview_answers_the_page_manager_shortcuts():
    """Ctrl+C / X / V / Z did nothing here while working one view over, because
    this view registered three lone QShortcuts instead of the shared filter."""
    from PyQt6.QtCore import Qt as _Qt
    from tools.viewer.merge import MergeOrderWidget
    C = _Qt.KeyboardModifier.ControlModifier
    paths = [FX["normal"], FX["single"], FX["framed"]]
    w = MergeOrderWidget(paths); w.resize(950, 650); w.show()
    _app.processEvents()
    g = w._grid
    g.setFocus()

    _send_key(g, _Qt.Key.Key_A, C)
    assert len(g._selected) == 3, "Ctrl+A"
    _send_key(g, _Qt.Key.Key_D, C)
    assert not g._selected, "Ctrl+D"

    g._selected = {1}; g._update_selection()
    _send_key(g, _Qt.Key.Key_C, C)
    _send_key(g, _Qt.Key.Key_V, C)
    assert len(g.get_paths()) == 4, f"Ctrl+C/Ctrl+V gave {len(g.get_paths())} files"
    assert g.get_paths().count(FX["single"]) == 2, "the copied file was not pasted"

    _send_key(g, _Qt.Key.Key_X, C)
    assert len(g.get_paths()) == 3, "Ctrl+X did not cut"
    _send_key(g, _Qt.Key.Key_Z, C)
    assert len(g.get_paths()) == 4, "Ctrl+Z did not undo the cut"

    g._selected = {0}; g._update_selection()
    _send_key(g, _Qt.Key.Key_Delete)
    assert len(g.get_paths()) == 3, "Delete"
    _send_key(g, _Qt.Key.Key_Z, C)
    assert len(g.get_paths()) == 4, "Ctrl+Z did not undo the delete"

    # a drag is undoable too
    order = g.get_paths()
    g._selected = {0}; g.handle_drop(0, 3)
    _spin(5, 0.0)
    assert g.get_paths() != order, "drag did not reorder"
    _send_key(g, _Qt.Key.Key_Z, C)
    assert g.get_paths() == order, "Ctrl+Z did not undo the drag"

    # typing in the selection box keeps its own Ctrl+A
    w.sel_edit.setFocus(); w.sel_edit.setText("1,2"); _spin(5, 0.0)
    before = set(g._selected)
    _send_key(w.sel_edit, _Qt.Key.Key_A, C)
    assert g._selected == before, "Ctrl+A in the text field hijacked the file selection"


def test_grid_shortcuts_leave_multiline_editors_and_other_modifiers_alone():
    from unittest.mock import patch
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QApplication, QPlainTextEdit, QTextEdit
    from tools.viewer.shortcuts import ThumbGridShortcutFilter

    calls = []
    class Grid:
        def select_all(self): calls.append('select')
        def deselect_all(self): calls.append('deselect')

    def action(): calls.append('action')
    shortcut = ThumbGridShortcutFilter(lambda: True, Grid(), action, action,
                                      action, action, action, action)
    ctrl = Qt.KeyboardModifier.ControlModifier
    shift = Qt.KeyboardModifier.ShiftModifier
    alt = Qt.KeyboardModifier.AltModifier
    with patch.object(QApplication, 'activeModalWidget', return_value=None):
        for editor in (QPlainTextEdit(), QTextEdit()):
            with patch.object(QApplication, 'focusWidget', return_value=editor):
                for kind, key, mods in ((QEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier),
                                        (QEvent.Type.KeyPress, Qt.Key.Key_A, ctrl),
                                        (QEvent.Type.ShortcutOverride, Qt.Key.Key_A, ctrl)):
                    event = QKeyEvent(kind, key, mods)
                    assert not shortcut.eventFilter(editor, event)
                    if kind == QEvent.Type.ShortcutOverride:
                        assert not event.isAccepted()
            editor.deleteLater()
        with patch.object(QApplication, 'focusWidget', return_value=None):
            for key, mods in ((Qt.Key.Key_Delete, shift), (Qt.Key.Key_C, ctrl | alt),
                              (Qt.Key.Key_A, ctrl | shift)):
                assert not shortcut.eventFilter(None, QKeyEvent(QEvent.Type.KeyPress, key, mods))
            assert shortcut.eventFilter(None, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Z, ctrl | shift))
    assert calls == ['action']


def test_merge_preview_has_no_rotate_button():
    """Rotating a whole file means nothing, and the zoom-reset button was
    wearing the page manager's rotate-left glyph, so it read as one. Same fix
    the page manager already had: label it 1:1."""
    from tools.viewer.merge import MergeOrderWidget
    from tools.viewer.page_grid import PageGrid
    w = MergeOrderWidget([FX["normal"], FX["single"]])
    labels = [b.text() for b in w._zoom_btns]
    assert "↺" not in labels and "↻" not in labels, \
        f"the merge view still shows a rotate glyph: {labels}"
    assert "1:1" in labels, f"zoom reset is missing: {labels}"
    assert not hasattr(w._grid, "rotate_selected"), \
        "the file grid should not offer rotation at all"
    # the page manager keeps its real rotate buttons
    assert hasattr(PageGrid, "rotate_selected")


def test_preview_reports_files_it_could_not_convert():
    """A file that fails to convert is dropped from the merge. The user has to
    be told which one, or they get a document quietly missing pages — the
    removed chooser dialog was the only thing that ever showed those errors."""
    from PyQt6.QtWidgets import QMessageBox
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget
    broken = os.path.join(_TMP, "broken.png")
    with open(broken, "wb") as f:
        f.write(b"this is not an image")
    paths = [FX["normal"], broken, FX["single"]]

    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    vp.show_merge_tab(paths)
    _app.processEvents()
    warned = []
    orig = QMessageBox.warning
    QMessageBox.warning = staticmethod(lambda *a, **k: warned.append(a))
    try:
        vp.tabs.currentWidget()._confirm()
        assert _settle(vp, lambda: not any(isinstance(vp.tabs.widget(i), MergeOrderWidget)
                                           for i in range(vp.tabs.count()))), \
            "the merge never completed"
    finally:
        QMessageBox.warning = orig
    out = vp.tabs.currentWidget().pdf_path
    assert len(PdfReader(out, strict=False).pages) == 6, "the good files must still merge"
    assert warned, "the unconvertible file was dropped without a word"
    assert "broken.png" in " ".join(str(x) for x in warned[0]), warned[0]
    _dispose(vp)


def test_preview_survives_fast_clicks():
    """Hammering the preview must not start a second job behind the first.

    Two conversions at once used to overwrite the panel's single worker
    attribute, dropping the last reference to a QThread that was still running
    — which Qt answers by aborting the process. Two previews converting side by
    side must both finish, each into its own output."""
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget
    from tools.viewer.tab import PdfTab
    vp = PageViewerPanel(); vp.resize(900, 600); vp.show()
    set_a = [FX["normal"], FX["image"]]      # the image forces real work
    set_b = [FX["single"], FX["framed"], FX["image"]]
    vp.show_merge_tab(set_a); vp.show_merge_tab(set_b)
    previews = [vp.tabs.widget(i) for i in range(vp.tabs.count())
                if isinstance(vp.tabs.widget(i), MergeOrderWidget)]
    assert len(previews) == 2, "different file sets each need their own tab"
    a, b = previews
    assert a.tmp_dir != b.tmp_dir, "previews must not share a conversion dir"

    from threading import Event
    from unittest.mock import patch
    from tools.multi_open import convert_files
    from tools.jobs import active_jobs
    running = lambda: [j for j in active_jobs() if j.name == "convert-files"]
    release = Event()
    def overlapping_conversion(*args):
        assert release.wait(10), "test never released the conversion jobs"
        return convert_files(*args)

    # Fast image conversions can finish before the second click. Hold their
    # bodies until both have started, so this tests ownership rather than speed.
    with patch('tools.multi_open.convert_files', side_effect=overlapping_conversion):
        try:
            a._confirm()
            a._confirm(); a._do_open_separately(); a._do_cancel()  # ignored: busy
            assert len(running()) == 1, f"{len(running())} jobs after spamming one tab"
            assert not a._btn_go.isEnabled() and not a._btn_single.isEnabled()
            b._confirm()
            assert len(running()) == 2, "the running job was dropped"
        finally:
            release.set()

    assert _settle(vp, lambda: not any(isinstance(vp.tabs.widget(i), MergeOrderWidget)
                                       for i in range(vp.tabs.count()))), \
        "the merges never completed"
    outs = [vp.tabs.widget(i).pdf_path for i in range(vp.tabs.count())
            if isinstance(vp.tabs.widget(i), PdfTab)]
    assert len(outs) == 2, f"{len(outs)} merged tabs, expected 2"
    assert len(set(outs)) == 2, "both merges wrote to the same file"
    pages = sorted(len(PdfReader(o, strict=False).pages) for o in outs)
    assert pages == [3, 6], f"merged page counts {pages}, expected [3, 6]"
    _settle(vp, lambda: not running(), tries=100)
    assert not running(), "finished jobs were never released"
    _dispose(vp)


def test_closing_a_merge_tab_deletes_its_conversion_directory():
    """Opening several files converts them into a temp directory per tab, and
    closing the tab is what removes it.

    It never did. shutil was imported inside one method of the viewer module and
    used at module level in two others, so the rmtree raised NameError straight
    into `except Exception: pass` — every multi-file open left its converted
    PDFs on disk until reboot, silently."""
    import tempfile
    from tools.viewer.panel import PageViewerPanel
    from tools.viewer.merge import MergeOrderWidget

    vp = PageViewerPanel(); vp.resize(900, 700); vp.show()
    try:
        w = MergeOrderWidget([FX["normal"], FX["single"]])
        w.tmp_dir = tempfile.mkdtemp(prefix="folio_test_")
        with open(os.path.join(w.tmp_dir, "converted.pdf"), "w") as fh:
            fh.write("x")
        idx = vp.tabs.addTab(w, "merge")
        assert os.path.isdir(w.tmp_dir)
        vp._close_tab(idx)
        _spin(20, 0.0)
        assert not os.path.isdir(w.tmp_dir), \
            f"the conversion directory survived the tab: {w.tmp_dir}"
    finally:
        _dispose(vp); _app.processEvents()


def test_enter_merges():
    """Enter runs the tool in every panel, and this view's whole purpose is the
    one button it did not reach. A QDialog would have lent Enter to its default
    button; this is a plain widget in a tab, so it takes the same two
    QShortcuts BasePanel registers — Return and the keypad's separate Enter."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from tools.viewer.merge import MergeOrderWidget

    for key, label in ((Qt.Key.Key_Return, "Return"),
                       (Qt.Key.Key_Enter, "the keypad's Enter")):
        w = MergeOrderWidget([FX["normal"], FX["single"]])
        try:
            w.show(); w.activateWindow(); w.raise_(); _app.processEvents()
            assert w.isActiveWindow(), "fixture never got window focus"
            merged = []
            w.merge_confirmed.connect(lambda paths: merged.append(paths))
            QTest.keyClick(w, key); _app.processEvents()
            assert merged, f"{label} did not merge"
            assert len(merged[0]) == 2, merged
        finally:
            w.close(); w.deleteLater(); _app.processEvents()
    return "Return and the keypad's Enter both merge"


def test_enter_in_the_selection_box_applies_the_selection_and_does_not_merge():
    """That field's placeholder reads "z.B. 1, 3, 5-8, 12  →  Enter": Enter
    there is an instruction the app prints on the box itself.

    A window-wide shortcut is seen before the focused widget's own
    returnPressed, so merging on Enter unconditionally would have taken the
    key away from the one control that documents it — and started a merge
    while the user was still choosing what to merge.
    """
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from tools.viewer.merge import MergeOrderWidget

    w = MergeOrderWidget([FX["normal"], FX["single"]])
    try:
        w.show(); w.activateWindow(); w.raise_(); _app.processEvents()
        merged = []
        w.merge_confirmed.connect(lambda paths: merged.append(paths))
        w.sel_edit.setFocus(); _app.processEvents()
        QTest.keyClicks(w.sel_edit, "2"); _app.processEvents()
        QTest.keyClick(w.sel_edit, Qt.Key.Key_Return); _app.processEvents()
        assert not merged, "Enter in the selection box started a merge"
        assert sorted(w._grid._selected) == [1], \
            f"the typed selection was not applied: {sorted(w._grid._selected)}"
    finally:
        w.close(); w.deleteLater(); _app.processEvents()
    return "the selection box keeps Enter, and nothing merges behind it"
