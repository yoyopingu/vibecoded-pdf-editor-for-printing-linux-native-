"""The Layout preview: same geometry as the file, and no endless work."""
import os
import time
from contextlib import contextmanager
from unittest.mock import patch

import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageStat
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QImage, QWheelEvent
from reportlab.pdfgen.canvas import Canvas

import tools.render.queue as render_queue
from tests.support import FX, _TMP, _app, _dispose, _open_single_view
from tools import paper
from tools._base import ensure_view_snapshot
from tools.app_state import AppState
from tools.jobs import null_progress
from tools.panels import crop_resize
from tools.panels._press_boxes import write_press_boxes
from tools.panels._shared import MM_TO_PT, PaperFormatSelector
from tools.panels.crop_resize import CropResizePanel
from tools.panels.nup import _nup_sheet_count, _nup_sheet_of, _nup_sheet_pages, write_nup
from tools.viewer.model import PageModel


def _mixed_document(name):
    """Mixed sizes, turned and cropped pages, and one with its own piece boxes."""
    path = os.path.join(_TMP, name)
    canvas = Canvas(path)
    for w, h in ((400, 600), (600, 400), (300, 300), (400, 600), (595, 842)):
        canvas.setPageSize((w, h))
        canvas.setFillColorRGB(.8, .1, .1)
        canvas.rect(20, 30, w * .4, h * .2, fill=1, stroke=0)
        canvas.setFillColorRGB(.1, .2, .8)
        canvas.rect(w * .6, h * .6, w * .3, h * .3, fill=1, stroke=0)
        canvas.showPage()
    canvas.save()
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pages = pdf.pages
        pages[1].Rotate = 90
        pages[2].CropBox = [30, 0, 300, 250]
        pages[3].CropBox = [50, 80, 350, 500]
        pages[3].Rotate = 270
        pages[4].BleedBox = [20, 20, 575, 822]
        pages[4].TrimBox = [30, 30, 565, 812]
        pdf.save()
    return path


@contextmanager
def _panel(path, model):
    state = AppState.get()
    state.page_model = model
    state.open_pdf(path)
    panel = CropResizePanel()
    panel.resize(1100, 800)
    try:
        yield panel
    finally:
        _dispose(panel)
        state.page_model = None
        state.open_pdf("")


def _assert_same_sheet(pixmap, path, index, what):
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGB888)
    bits = image.constBits()
    bits.setsize(image.sizeInBytes())
    shown = Image.frombytes("RGB", (image.width(), image.height()), bytes(bits),
                            "raw", "RGB", image.bytesPerLine())
    document = pdfium.PdfDocument(path)
    try:
        page = document[index]
        written = page.render(scale=shown.width / page.get_width()).to_pil().convert("RGB")
    finally:
        document.close()
    assert abs(shown.height - written.height) <= 2, (what, shown.size, written.size)
    different = ImageChops.difference(shown, written.resize(shown.size)).convert("L")
    different = different.crop((3, 3, shown.width - 3, shown.height - 3))
    share = ImageStat.Stat(different.point(lambda v: 255 if v > 90 else 0)).mean[0] / 255
    assert share < .012, f"{what}: {share:.1%} of the sheet differs"


def test_preview_and_file_agree_for_turned_cropped_and_mixed_pages():
    path = _mixed_document("layout_mixed.pdf")
    model = PageModel(5)
    model.order = [3, 1, 4, 0, 2]
    model.rotations = {0: 90, 2: 180}
    out = os.path.join(_TMP, "layout_out.pdf")
    with _panel(path, model) as panel, \
         patch.object(crop_resize, "paint_boxes"):      # guides are not printed
        flat = ensure_view_snapshot(path)

        def a3_with_a5(mode):
            panel._media_format.set_format("A3")
            panel._crop_format.set_format("A5")
            panel._crop_scale.setCurrentIndex(panel._crop_scale.findData(mode))

        setups = {
            "unchanged": lambda: None,
            "70 %": lambda: panel._media_pct.setValue(70),
            "margins": lambda: [field.setValue(mm) for field, mm in
                                zip(panel._crop_edges.fields, (5, -8, 12, 3))],
            "cut into A5 on A3": lambda: a3_with_a5("cut"),
            "stretched into A5 on A3": lambda: a3_with_a5("stretch"),
        }
        for name, setup in setups.items():
            panel._reset_values()
            panel.apply_all.setChecked(True)
            setup()
            write_press_boxes(
                flat, out, None, tuple(mm * MM_TO_PT for mm in panel._margins_mm()),
                panel._media_target, panel._crop_target, panel._press_settings(),
                null_progress())
            for index in range(5):
                panel._preview_index = index
                pixmap, info = panel._render_preview(420, 420, 1.0)
                assert pixmap is not None, (name, info)
                _assert_same_sheet(pixmap, out, index, (name, index))
            if name not in ("unchanged", "margins"):
                continue
            panel.nup.button.setChecked(True)
            panel.out_fmt.set_format("A4")
            for order in range(4):
                panel.src_combo.setCurrentIndex(order)
                panel.crop_marks.setChecked(order == 0)
                positions = panel._preview_positions()
                write_nup(flat, out, positions, panel._nup_reference(positions),
                          panel._nup_settings(), null_progress())
                for sheet in range(min(2, _nup_sheet_count(5, 4, order))):
                    panel._sheet_index = sheet
                    pixmap, info = panel._render_preview(420, 420, 1.0)
                    assert pixmap is not None, (name, order, info)
                    _assert_same_sheet(pixmap, out, sheet, (name, "N-Up", order, sheet))


def test_a_page_that_cannot_be_drawn_is_not_requested_for_ever():
    path = _mixed_document("layout_unreadable.pdf")
    asked = []

    def unreadable(*_args, **_kwargs):
        asked.append(True)

    with patch.object(render_queue, "_render_image", side_effect=unreadable), \
         _panel(path, PageModel(5)) as panel:
        panel.show()

        def requests(seconds=0.5):
            asked.clear()
            until = time.time() + seconds
            while time.time() < until:
                _app.processEvents()
                time.sleep(0.002)
            return len(asked)

        # One per size the pane is laid out at, not one per answer.
        assert 1 <= requests() <= 6
        assert panel._preview_failed is not None
        panel.nup.button.setChecked(True)
        assert 1 <= requests() <= 12
        assert requests(0.2) == 0


def test_the_sheet_shown_for_a_page_holds_that_page():
    for pages in (1, 5, 8, 13, 24):
        for cells in (1, 2, 4, 6):
            for order in range(4):
                for position in range(pages):
                    sheet = _nup_sheet_of(position, pages, cells, order)
                    assert position in _nup_sheet_pages(pages, cells, order, sheet, 2), (
                        pages, cells, order, position)


def test_a_selected_paper_survives_changes_in_the_settings():
    selector = PaperFormatSelector(before=["Wie Vorlage"], after=["Zuletzt"])
    try:
        selector.set_format("A5")
        size = selector.target_size_pt()
        paper.set_hidden("A5", True)
        paper.add_custom("Ladenformat", 100, 150)
        assert selector.target_size_pt() == size
        changes = []
        selector.changed.connect(lambda: changes.append(True))
        selector._refresh_papers()
        offered = [selector.combo.itemText(i) for i in range(selector.combo.count())]
        assert offered[0] == "Wie Vorlage" and offered[-1] == "Zuletzt"
        assert any("Ladenformat" in name for name in offered)
        assert len(offered) == len(set(offered))
        assert selector.target_size_pt() == size and not changes
        paper.set_hidden("A5", False)
        paper.remove_custom("Ladenformat")
        selector._refresh_papers()
        fresh = PaperFormatSelector(before=["Wie Vorlage"], after=["Zuletzt"])
        assert [fresh.combo.itemText(i) for i in range(fresh.combo.count())] == [
            selector.combo.itemText(i) for i in range(selector.combo.count())]
        _dispose(fresh)
    finally:
        paper.set_hidden("A5", False)
        paper.remove_custom("Ladenformat")
        _dispose(selector)


def test_a_sideways_swipe_neither_turns_the_page_nor_zooms():
    viewer, view = _open_single_view(FX["normal"])
    try:
        view.go_to(3)
        zoom = view._zoom
        for modifier in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ControlModifier):
            view.wheelEvent(QWheelEvent(
                QPointF(50, 50), QPointF(50, 50), QPoint(0, 0), QPoint(120, 0),
                Qt.MouseButton.NoButton, modifier, Qt.ScrollPhase.NoScrollPhase, False))
        assert view._current == 2 and view._zoom == zoom
    finally:
        _dispose(viewer)
