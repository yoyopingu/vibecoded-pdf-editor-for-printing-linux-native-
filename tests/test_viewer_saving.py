"""Saving, closing and replacing documents without losing anyone's pages."""
import os
import shutil
from contextlib import contextmanager
from unittest.mock import patch

from PIL import Image
from PyQt6 import sip
from PyQt6.QtWidgets import QMessageBox

from tests.support import FX, _TMP, _dispose, _page_labels, _settle, _spin, _wait_for
from tools.app_state import AppState
from tools.viewer import panel as viewer_panel
from tools.viewer.manage import ManagePanel
from tools.viewer.panel import PageViewerPanel

ANSWER = QMessageBox.StandardButton


@contextmanager
def _viewer(*names):
    """A viewer with a private copy of the five-page fixture per name."""
    viewer = PageViewerPanel()
    viewer.resize(900, 600)
    viewer.show()
    try:
        tabs = []
        for name in names:
            path = os.path.join(_TMP, name)
            if not os.path.exists(path):
                shutil.copyfile(FX["normal"], path)
            tabs.append(viewer._add_pdf_tab(path))
        _spin(5, 0.01)
        yield viewer, tabs
    finally:
        ManagePanel._shared_clipboard = []
        _dispose(viewer)


def _picking(path):
    return patch.object(viewer_panel.QFileDialog, "getSaveFileName",
                        return_value=(path, "PDF (*.pdf)"))


def _shown(tab):
    """The label of every page this tab shows, read from where it reads it."""
    return [_page_labels(path)[index] for path, index in
            (tab.model.page_source(uid, tab.pdf_path) for uid in tab.model.order)]


def test_a_failed_save_is_reported_and_keeps_the_changes():
    with _viewer("save_fails.pdf") as (viewer, [tab]):
        tab.model.order.reverse()
        for save in (viewer._save_current, viewer._save_as_current):
            with patch.object(tab, "save_to", side_effect=OSError("disk full")), \
                 _picking(os.path.join(_TMP, "save_fails_as.pdf")), \
                 patch.object(QMessageBox, "warning") as warning:
                save()
            assert "disk full" in warning.call_args.args[2]
            assert tab.model.is_modified()


def test_selected_pages_cannot_replace_the_document_they_come_from():
    with _viewer("subset_source.pdf") as (viewer, [tab]):
        viewer._toggle_manage()
        tab.model.selected = {tab.model.order[0]}
        with _picking(tab.pdf_path), patch.object(QMessageBox, "warning") as warning:
            viewer._save_as_current()
        warning.assert_called_once()
        assert len(_page_labels(tab.pdf_path)) == len(tab.model.order) == 5


def test_an_existing_file_reached_by_adding_the_suffix_is_asked_about():
    target = os.path.join(_TMP, "suffix_target.pdf")
    with _viewer("suffix_source.pdf") as (viewer, [_tab]):
        with open(target, "w") as file:
            file.write("someone else's")
        with _picking(target[:-4]), \
             patch.object(QMessageBox, "question", return_value=ANSWER.No) as question:
            viewer._save_as_current()
        question.assert_called_once()
        with open(target) as file:
            assert file.read() == "someone else's"


def test_closing_asks_about_page_changes_and_only_about_those():
    with _viewer("close_asks.pdf") as (viewer, [tab]):
        original = _page_labels(tab.pdf_path)
        tab.model.order.reverse()
        with patch.object(QMessageBox, "question", return_value=ANSWER.Cancel):
            viewer._close_tab(0)
        assert viewer.tabs.count() == 1
        with patch.object(QMessageBox, "question", return_value=ANSWER.Save):
            assert viewer.can_close(0)
        assert _page_labels(tab.pdf_path) == original[::-1]
        with patch.object(QMessageBox, "question") as question:
            tab._build_manage_once()
            tab._manage_panel.grid.rotate_selected(90)
            tab._manage_panel._undo()
            viewer._close_tab(0)
        question.assert_not_called()
        assert viewer.tabs.count() == 0


def test_saving_leaves_the_pages_other_tabs_took_from_the_file():
    with _viewer("shared.pdf", "shared.pdf", "borrower.pdf") as (viewer, [saver, twin, borrower]):
        labels = _page_labels(saver.pdf_path)
        for tab in (twin, borrower):
            tab._build_manage_once()
        # The borrower holds page 5 of the file, and could bring back page 4.
        fourth, fifth = ((saver.pdf_path, index, 0) for index in (3, 4))
        borrower.model.selected.clear()
        borrower._manage_panel._insert_pages([fourth])
        borrower._manage_panel._undo()
        borrower._manage_panel._insert_pages([fifth])
        ManagePanel._shared_clipboard = [fifth]
        borrowed = _shown(borrower)

        viewer.tabs.setCurrentIndex(0)
        del saver.model.order[1:]
        viewer._save_current()
        assert _page_labels(saver.pdf_path) == _shown(saver) == labels[:1]
        assert _shown(twin) == labels
        assert not twin.model.is_modified() and not twin.model.matches_file()
        assert _shown(borrower) == borrowed and borrowed[-1] == labels[4]
        saver._build_manage_once()
        saver._manage_panel._paste()
        assert _shown(saver) == [labels[0], labels[4]]

        # What the twin takes from the file now is the new version of it.
        twin._manage_panel._insert_pages([(saver.pdf_path, 0, 0)])
        assert _shown(twin) == labels + labels[:1]


def test_saving_a_temporary_document_asks_where_to():
    image = os.path.join(_TMP, "customer.png")
    Image.new("RGB", (60, 60), "red").save(image)
    target = os.path.join(_TMP, "customer_saved.pdf")
    with _viewer() as (viewer, _tabs):
        tab = viewer._open(image)
        with _picking(target) as picker:
            viewer._save_current()
            assert picker.call_args.args[2] == os.path.join(_TMP, "customer.pdf")
            assert tab.pdf_path == target and os.path.isfile(target)
            # It has a real file now, so the next save goes there.
            viewer._save_current()
            picker.assert_called_once()


def test_a_closed_tab_is_deleted_with_its_pages():
    with _viewer("closed.pdf") as (viewer, [tab]):
        assert _settle(viewer, lambda: tab.single._last_pm is not None)
        viewer._close_tab(0)
        assert _wait_for(lambda: sip.isdeleted(tab))


def test_a_tab_emptied_by_a_drop_outlives_the_drag():
    with _viewer("dragged.pdf") as (viewer, [tab]):
        viewer._toggle_manage()
        card = next(tab._manage_panel.grid._cards[i]
                    for i in tab._manage_panel.grid._live_cards)
        tab.model.select_all()
        card.dragging = True              # as inside QDrag.exec
        assert viewer._drop_card_on_tab_bar(card)
        assert viewer.tabs.indexOf(tab) < 0
        _spin(10, 0.02)
        assert not sip.isdeleted(tab)
        card.dragging = False
        assert _wait_for(lambda: sip.isdeleted(tab))


def test_status_messages_reach_the_screen():
    with _viewer("status.pdf") as (viewer, _tabs):
        AppState.get().status_message.emit("Gespeichert: x")
        assert viewer._viewer_info.text() == "Gespeichert: x"
        viewer._clear_status()
        assert viewer._viewer_info.text() == ""


def test_a_merge_that_cannot_be_assembled_can_be_tried_again():
    with _viewer() as (viewer, _tabs):
        widget = viewer.show_merge_tab([FX["normal"], FX["single"]])
        with patch("tools.multi_open.merge_documents", side_effect=OSError("disk full")):
            widget._confirm()
            assert _wait_for(lambda: not widget._busy)
        assert "disk full" in viewer._viewer_info.text()
        widget._confirm()
        assert _wait_for(lambda: viewer._current() is not None, timeout=10)
        assert viewer.tabs.count() == 1
        assert len(viewer._current().model.order) == 6
        assert viewer._current().save_suggestion == os.path.join(
            os.path.dirname(FX["normal"]), "zusammengefuehrt.pdf")


def test_a_late_render_keeps_the_place_the_wheel_is_holding():
    with _viewer("late_zoom.pdf") as (viewer, [tab]):
        view = tab.single
        assert _settle(viewer, lambda: view._render_task is None and view._last_pm is not None)
        image = view._last_pm.toImage()
        view._apply_zoom(3.0, 10.0, view._view.height() - 10.0)
        wanted = view._scroll_y
        assert wanted > 0
        view._on_page_ready(view._render_gen, image, 0, 0,
                            view._page_w_pt, view._page_h_pt, 1.0, [])
        assert view._scroll_y == wanted and view._zoom_timer.isActive()


def test_crops_written_for_pages_changed_meanwhile_are_dropped():
    with _viewer("late_crop.pdf") as (_viewer_, [tab]):
        view = tab.single
        view._ask_quick_crop_scope = lambda: True
        view._apply_quick_crop(.1, .1, .9, .9)
        assert not view._crop_btn.isEnabled()
        tab.model.rotations[tab.model.order[2]] = 90
        assert _wait_for(lambda: view._crop_job is None)
        assert not tab.model.foreign_src and view._crop_btn.isEnabled()
        assert not view._quick_crop_undo.canUndo()
