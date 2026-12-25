"""
Tools Crop.
"""
import os
import shutil
from threading import Event
from unittest.mock import patch
from pypdf import PdfReader
from PIL import Image
import pypdfium2 as pdfium
from tools.panels.crop_resize import CropResizePanel
import tools.panels.crop_resize as crop_resize
from tools.panels._cropmarks import _crop_mark_segments
from tests.support import (FX, MM, _TMP, _ink_margins, _nup,
                           _dispose, _open, _open_single_view, _sync_async, _wait_for)


def test_finished_size_with_bleed_and_trim_marks_on_custom_stock():
    from tools.i18n import tr
    from tests.support import _app

    _open(FX["framed"])
    panel = CropResizePanel()
    panel.resize(1000, 740)
    panel._tool_splitter.setSizes([340, 660])
    panel.show()
    try:
        panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._media_format.set_custom_size(230, 320)
        panel._crop_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._crop_format.set_custom_size(216, 303)
        panel.trim.button.click()
        panel._trim_format.set_format("A4")
        panel._press_marks.setChecked(True)
        _app.processEvents()
        assert panel._tool_scroll.horizontalScrollBar().maximum() == 0
        assert panel.trim.body.isVisible() and not panel.sheet.body.isVisible()
        assert all(field.isVisible() for field in panel._trim_size)
        assert tuple(field.value() for field in panel._trim_size) == (210, 297)
        assert panel._press_marks.isVisible()
        assert _wait_for(lambda: "TrimBox" in panel._preview_info.text())
        assert "210 × 297" in panel.trim.size_label.text()
        out = os.path.join(_TMP, "trim_bleed.pdf")
        opened = []
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda path, *_: opened.append(path)
        panel._run_action()
        assert panel.stop_btn.isVisible() and not panel._reset.isVisible()
        assert _wait_for(lambda: opened == [out])
        assert panel._reset.isVisible() and not panel.stop_btn.isVisible()
        page = PdfReader(out).pages[0]
        for box, expected in ((page.mediabox, (0, 0, 230, 320)),
                              (page.cropbox, (0, 0, 230, 320)),
                              (page.bleedbox, (7, 8.5, 223, 311.5)),
                              (page.trimbox, (10, 11.5, 220, 308.5))):
            assert all(abs(float(a) / MM - b) < .01 for a, b in zip(box, expected))
        assert "CENTER" in page.extract_text()
        # Inspect the exact preview segments and their exported PDF strokes.
        # The corner pattern stays intact, and guides sit in the waste strip
        # so they survive the two perpendicular cuts.
        panel._mark_pattern.setCurrentIndex(panel._mark_pattern.findData("guides"))
        with patch.object(panel, "_render_sheet", wraps=panel._render_sheet) as draw:
            preview, _ = panel._render_preview(600, 800, 1)
            assert preview is not None
            preview_segments = draw.call_args.args[-2][3]
        opened.clear()
        panel._run_action()
        assert _wait_for(lambda: opened == [out])
        page = PdfReader(out).pages[0]
        stream = page["/Contents"][-1].get_object().get_data()
        segments = [tuple(float(line.split()[i]) for i in (0, 1, 3, 4))
                    for line in stream.splitlines() if line.endswith(b" l S")]
        assert len(segments) == len(preview_segments) == 16
        assert all(abs(a - b) < .006 for actual, expected in zip(segments, preview_segments)
                   for a, b in zip(actual, expected))
        tx0, ty0, tx1, ty1 = map(float, page.trimbox)
        guides = segments[8:]
        for x in (tx0 - MM, tx1 + MM):
            vertical = [(y0, y1) for x0, y0, x1, y1 in guides if abs(x0 - x) < .01 and x0 == x1]
            assert len(vertical) == 2 and all(ty0 < y0 < y1 < ty1 for y0, y1 in vertical)
        for y in (ty0 - MM, ty1 + MM):
            horizontal = [(x0, x1) for x0, y0, x1, y1 in guides if abs(y0 - y) < .01 and y0 == y1]
            assert len(horizontal) == 2 and all(tx0 < x0 < x1 < tx1 for x0, x1 in horizontal)
        stock = (0, 0, 230 * MM, 320 * MM)
        for pattern, count in (("registration", 16), ("outline", 4)):
            panel._mark_pattern.setCurrentIndex(panel._mark_pattern.findData(pattern))
            bleed, trim, marks = panel._press_settings().box_geometry(
                216 * MM, 303 * MM, (7 * MM, 8.5 * MM), stock)
            assert len(marks) == count
            if pattern == "registration":
                bx0, by0, bx1, by1 = bleed
                for a, b in zip(marks[8::2], marks[9::2]):
                    x, y = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2
                    assert (x, y) == ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
                    assert x < bx0 or x > bx1 or y < by0 or y > by1
            else:
                x0, y0, x1, y1 = trim
                assert marks == [(x0 - .25, y0, x0 - .25, y1),
                                 (x1 + .25, y0, x1 + .25, y1),
                                 (x0, y0 - .25, x1, y0 - .25),
                                 (x0, y1 + .25, x1, y1 + .25)]
        # Turning the marks off keeps the selected pattern and exports only ink.
        panel._press_marks.setChecked(False)
        assert panel._mark_pattern.currentData() == "outline"
        opened.clear()
        panel._run_action()
        assert _wait_for(lambda: opened == [out])
        left, right, bottom, top = _ink_margins(out)
        assert abs(left - 7.88) < .5 and abs(right - 7.88) < .5
        assert abs(bottom - 8.5) < .5 and abs(top - 8.5) < .5
        panel._crop_format.set_format("A3  (297x420mm)")
        image, reason = panel._render_preview(320, 420, 1)
        assert image is None and "BleedBox" in reason
    finally:
        _dispose(panel)


def test_crop_sections_show_sheet_size_and_bleedbox_labels():
    from tools.i18n import tr

    _open(FX["framed"])
    panel = CropResizePanel()
    try:
        assert [section.tag.text() for section in panel.sections] == [
            tr("Blattgröße"), "BleedBox", "TrimBox"]
        assert panel.sections[1].caption.text() == tr("Beschnitt")
        assert not hasattr(panel, "bleed") and not hasattr(panel, "_grow_bleed")
        panel._reset.click()
        assert panel.media.button.isChecked() and not panel.sheet.button.isChecked()
        assert not hasattr(panel, "_trim_insets")
        assert panel._render_preview(400, 500, 1)[0] is not None
        assert tuple(field.value() for field in panel._trim_size) == (204, 291)
        assert panel._press_settings().trim_size is None
    finally:
        _dispose(panel)


def test_cut_marks_on_small_stock_use_declared_boxes_and_keep_room_when_extending():
    import pikepdf
    from tools.i18n import tr

    source = os.path.join(_TMP, "small-stock-with-bleed.pdf")
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(96 * MM, 67 * MM))
        page.obj["/BleedBox"] = pikepdf.Array([v * MM for v in (2.5, 3, 93.5, 64)])
        page.obj["/TrimBox"] = pikepdf.Array([v * MM for v in (3.5, 4, 92.5, 63)])
        pdf.save(source)

    _open(source)
    panel = CropResizePanel()
    try:
        panel._press_marks.setChecked(True)
        assert _wait_for(lambda: (panel._render_preview(560, 420, 1, async_load=True)[0]
                                  is not None and panel._piece_boxes))
        out = os.path.join(_TMP, "small-stock-cut-marks.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        _sync_async(panel)
        # Include a tight but usable 0.75 mm slug along the horizontal axis.
        for width, height in ((96, 67), (92.5, 67), (106, 77)):
            if width != 96:
                panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
                panel._media_format.set_custom_size(width, height)
            with patch.object(panel, "_render_sheet", wraps=panel._render_sheet) as draw:
                preview, _ = panel._render_preview(560, 420, 1)
                assert preview is not None
                preview_marks = draw.call_args.args[-2][3]
            panel._run_action()
            with pikepdf.open(out) as pdf:
                page = pdf.pages[0]
                dx, dy = (width - 96) / 2, (height - 67) / 2
                for box, expected in ((page.mediabox, (0, 0, width, height)),
                                      (page.bleedbox, (2.5 + dx, 3 + dy, 93.5 + dx, 64 + dy)),
                                      (page.trimbox, (5.5 + dx, 6 + dy, 90.5 + dx, 61 + dy))):
                    assert all(abs(float(a) / MM - b) < .001 for a, b in zip(box, expected))
                stream = page.obj.Contents[-1].read_bytes()
                marks = [tuple(float(line.split()[i]) for i in (0, 1, 3, 4))
                         for line in stream.splitlines() if line.endswith(b" l S")]
                assert len(marks) == len(preview_marks) == 16
                assert all(abs(a - b) <= .006 for actual, expected in zip(marks, preview_marks)
                           for a, b in zip(actual, expected))
                assert all(0 < x < width * MM and 0 < y < height * MM
                           for x0, y0, x1, y1 in marks for x, y in ((x0, y0), (x1, y1)))
    finally:
        _dispose(panel)


def test_press_layout_writes_nested_boxes_and_trim_marks_on_selected_pages():
    import pikepdf
    from tools.i18n import tr
    from tools.pagebox import read_display_boxes
    from tools.panels._prepress import page_bleed

    state = _open(FX["mixed"])
    state.page_model.selected = {state.page_model.order[0]}
    state.page_model.rotations[state.page_model.order[0]] = 90
    panel = CropResizePanel()
    try:
        panel._media_format.set_format("A5")
        panel._crop_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._crop_format.set_custom_size(123, 190)
        panel._trim_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._trim_format.set_custom_size(115, 184)
        panel._press_marks.setChecked(True)
        preview, status = panel._render_preview(445, 630, 1)
        assert preview is not None
        assert all(name in status for name in ("CropBox", "BleedBox", "TrimBox"))
        assert abs(preview.width() / preview.height() - 148 / 210) < 0.01

        def close_rect(actual, expected_mm):
            assert all(abs(float(a) / MM - b) < 0.02 for a, b in zip(actual, expected_mm))

        out = os.path.join(_TMP, "press_layout.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        _sync_async(panel)
        panel._run_action()
        with pikepdf.open(out) as output, pikepdf.open(FX["mixed"]) as original:
            page = output.pages[0]
            close_rect(page.cropbox, (0, 0, 148, 210))
            close_rect(page.bleedbox, (12.5, 10, 135.5, 200))
            close_rect(page.trimbox, (16.5, 13, 131.5, 197))
            assert int(page.obj.Rotate) == 0
            assert list(output.pages[1].cropbox) == list(original.pages[1].cropbox)
            assert "/TrimBox" not in output.pages[1].obj
            marks = [line.split() for line in page.obj.Contents[-1].read_bytes().splitlines()
                     if line.endswith(b" l S")]
            assert len(marks) == 16
            bx0, by0, bx1, by1 = map(float, page.bleedbox)
            tx0, ty0, tx1, ty1 = map(float, page.trimbox)
            for ax, ay, _, bx, by, *_ in marks[:8]:
                ax, ay, bx, by = map(float, (ax, ay, bx, by))
                assert 0 < min(ax, bx) <= max(ax, bx) < 148 * MM
                assert 0 < min(ay, by) <= max(ay, by) < 210 * MM
                if ay == by:
                    assert min(abs(ay - ty0), abs(ay - ty1)) < .01
                    assert max(ax, bx) < bx0 or min(ax, bx) > bx1
                else:
                    assert min(abs(ax - tx0), abs(ax - tx1)) < .01
                    assert max(ay, by) < by0 or min(ay, by) > by1

        assert abs(page_bleed(out)[1][0] - 3) < 0.02
        width, height, boxes = read_display_boxes(out, 0, 90)
        close_rect((0, 0, width, height), (0, 0, 210, 148))
        close_rect(boxes["TrimBox"], (13, 16.5, 197, 131.5))
    finally:
        _dispose(panel)


def test_press_layout_validates_stock_and_can_position_artwork_off_center():
    from tools.panels._press_boxes import PressBoxes

    for mode, scales in (("fit", (0.8, 0.8)), ("fill", (1.3, 1.3)),
                         ("stretch", (0.8, 1.3)), ("actual", (1, 1))):
        boxes = PressBoxes((10, 15, 10, 5), (3, 3, 3, 3), mode, (9, -6), None)
        bleed, _, placement, marks = boxes.layout(100, 150, 100, 100)
        sx, _, _, sy, dx, dy = placement
        assert (sx, sy) == scales and not marks
        assert abs(dx + 50 * sx - (bleed[0] + bleed[2]) / 2 - 9) < 0.001
        assert abs(dy + 50 * sy - (bleed[1] + bleed[3]) / 2 - 6) < 0.001

    fixed_trim = PressBoxes((10, 15, 10, 5), (0, 0, 0, 0), "actual",
                            (0, 0), None, (60, 100))
    _, trim, placement, _ = fixed_trim.layout(100, 150, 140, 180, (20, 10, 30, 10))
    assert trim == (20, 20, 80, 120)
    assert placement[4:] == (-30, -15)

    panel = CropResizePanel()
    try:
        _open(FX["normal"])
        panel._press_marks.setChecked(True)
        preview, message = panel._render_preview(400, 500, 1)
        assert preview is None and "BleedBox" in message
        out = os.path.join(_TMP, "press_layout_rejected.pdf")
        with open(out, "wb") as file:
            file.write(b"previous output")
        panel.save_pdf = lambda *_: out
        try:
            _sync_async(panel)
            panel._run_action()
        except ValueError as exc:
            assert str(exc) == message
        else:
            raise AssertionError("export accepted cut marks without room on the sheet")
        with open(out, "rb") as file:
            assert file.read() == b"previous output"
        # A source without declared bleed uses its original visible area.
        # Extending the paper on all sides now leaves room around that area.
        panel.sync_cb.setChecked(True)
        panel.cl2.setValue(-3)
        assert panel._render_preview(400, 500, 1)[0] is not None
        panel.open_result = lambda *_: None
        panel._run_action()
        page = PdfReader(out).pages[0]
        assert abs(float(page.bleedbox.left) / MM - 3) < .001
        assert abs(float(page.bleedbox.bottom) / MM - 3) < .001
    finally:
        _dispose(panel)


def test_press_layout_moves_printed_form_values_without_flattening_other_pages():
    from reportlab.pdfgen import canvas
    import pikepdf
    from tools.i18n import tr

    source = os.path.join(_TMP, "press_layout_form.pdf")
    form = canvas.Canvas(source)
    for name in ("first", "second"):
        form.acroForm.textfield(name=name, value=name, x=70, y=100)
        form.showPage()
    form.save()
    _open(source)
    panel = CropResizePanel()
    try:
        out = os.path.join(_TMP, "press_layout_form_output.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        _sync_async(panel)
        panel._trim_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._trim_format.set_custom_size(202, 289)

        def leftmost_printed_value():
            panel._run_action()
            page = PdfReader(out).pages[0]
            assert "first" in page.extract_text()
            with pikepdf.open(out) as pdf:
                assert not pdf.pages[0].obj.get("/Annots")
                fields = pdf.Root.AcroForm.Fields
                assert [str(field.T) for field in fields] == ["second"]
                assert fields[0].objgen == pdf.pages[1].obj.Annots[0].objgen
            return _ink_margins(out)[0]

        left = leftmost_printed_value()
        # A sheet-only change must move the printed value too, even with the
        # TrimBox equal to the BleedBox and no explicit bleed or marks.
        panel._trim_format.set_custom_size(210, 297)
        panel.cl2.setValue(-10)
        assert abs(leftmost_printed_value() - left - 10) < .3
    finally:
        _dispose(panel)


def test_press_layout_refuses_unflattened_printable_annotation():
    import pikepdf
    from tools.jobs import null_progress
    from tools.panels._press_boxes import PressBoxes, write_press_boxes

    source = os.path.join(_TMP, "press_unflattenable_mark.pdf")
    out = os.path.join(_TMP, "press_unflattenable_output.pdf")
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(200, 300))
        page.obj["/Annots"] = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Stamp,
            Rect=pikepdf.Array([20, 20, 80, 80]), F=4))])
        pdf.save(source)
    with open(out, "wb") as stream:
        stream.write(b"previous result")
    boxes = PressBoxes((0, 0, 0, 0), (0, 0, 0, 0), "actual", (0, 0), None)
    try:
        write_press_boxes(source, out, {0}, (0, 0, -10, -10), None, None,
                          boxes, null_progress())
    except RuntimeError as exc:
        assert "Stempel" in str(exc)
    else:
        raise AssertionError("a printable annotation without an appearance was accepted")
    with open(out, "rb") as stream:
        assert stream.read() == b"previous result"


def test_page_box_setting_refreshes_the_open_document_preview():
    from tools.app_state import AppState
    from tools.shell.settings import AppearanceDialog

    state = AppState.get()
    before = state.show_page_boxes()
    state.set_show_page_boxes(False)
    viewer, single = _open_single_view(FX["normal"])
    dialog = AppearanceDialog()
    try:
        assert single._view._page_boxes is None
        dialog._page_boxes.setChecked(True)
        dialog._save()
        assert state.show_page_boxes()
        assert _wait_for(lambda: single._view._page_boxes is not None)
        assert "CropBox" in single._view._page_boxes[2]
        state.set_show_page_boxes(False)
        assert single._view._page_boxes is None
    finally:
        _dispose(dialog, viewer)
        state.set_show_page_boxes(before)


def test_crop_preview_navigates_pages_it_will_change():
    """Browsing an unselected page also changes the crop job's target."""
    state = _open(FX["normal"])
    p = CropResizePanel()
    p._render_preview(400, 500, 1.0)
    assert p._page_bar.maximum() == 4
    p._page_bar.setValue(3)
    assert state.current_page == 3
    assert p._page_positions[p._preview_index] == 3
    assert "4" in p._page_status.text()

    # When the page manager has a selection, the job acts on that subset.
    # Preview navigation moves among those pages without changing the target.
    state.page_model.selected = {state.page_model.order[1],
                                 state.page_model.order[4]}
    p._render_preview(400, 500, 1.0)
    assert p._page_bar.maximum() == 1
    p._page_bar.setValue(1)
    assert p._page_positions[p._preview_index] == 4
    assert state.current_page == 3
    p.apply_all.setChecked(True)
    p._render_preview(400, 500, 1.0)
    assert p._page_bar.maximum() == 4
    p._page_bar.setValue(4)
    assert p._page_positions[p._preview_index] == 4
    assert state.current_page == 3, "all-pages browsing must not change the source selection"
    p.deleteLater()


def test_crop_preview_reuses_both_screen_render_caches():
    """A page already drawn by the viewer or grid must appear without another PDF render."""
    from tools.render.caches import _FullPageCache, _ThumbnailCache
    from tools.render.images import _render_image
    from tools.render.region import page_size_pt

    path = FX["normal"]
    _open(path)
    pw, ph = page_size_pt(path, 0)
    image = _render_image(path, 0, 800)
    try:
        for source in ("full", "thumbnail"):
            _FullPageCache.invalidate(path)
            _ThumbnailCache.invalidate(path)
            if source == "full":
                _FullPageCache.put(path, 0, 0, 800, 600,
                                   (image, pw, ph, image.width() / pw, []))
            else:
                _ThumbnailCache.put((path, 0, 0, image.width()), image)
            panel = CropResizePanel()
            try:
                preview, info = panel._render_preview(300, 420, 1.0,
                                                       async_load=True)
                assert preview is not None and panel._preview_task is None
                assert _wait_for(lambda: bool(panel._piece_boxes))
                preview, info = panel._render_preview(300, 420, 1.0, async_load=True)
                assert preview is not None and "rendert" not in info, source
                assert panel._preview_task is None, f"{source} triggered another PDF render"
            finally:
                panel.deleteLater()
    finally:
        _FullPageCache.invalidate(path)
        _ThumbnailCache.invalidate(path)


def test_crop_preview_reads_reordered_pages_without_flattening_the_document():
    """Inspecting a reordered view should stay responsive on a complex PDF."""
    import tools._base as base
    from tools.app_state import AppState

    _open(FX["normal"])
    model = AppState.get().page_model
    model.order.reverse()
    panel = CropResizePanel()
    original = base.ensure_view_snapshot

    def no_snapshot(_path):
        raise AssertionError("preview flattened the document on the GUI thread")

    base.ensure_view_snapshot = no_snapshot
    try:
        preview, _info = panel._render_preview(300, 420, 1.0,
                                               async_load=True)
        panel._media_format.set_format("A5  (148x210mm)")
        assert preview is not None
        assert panel._preview_source(FX["normal"], 0) == (FX["normal"], 4, 0)
    finally:
        base.ensure_view_snapshot = original
        panel.close()
        panel.deleteLater()


def test_crop_format_modes():
    _open(FX["normal"])
    def run(fmt_setter):
        p = CropResizePanel(); p.apply_all.setChecked(True)
        out = os.path.join(_TMP, "crop.pdf")
        p.save_pdf = lambda *a, **k: out
        p.open_result = lambda path, t="": None
        fmt_setter(p)
        _sync_async(p)
        p._run_action()
        mb = PdfReader(out).pages[0].mediabox
        return round(float(mb.width)/MM), round(float(mb.height)/MM)
    from tools.i18n import tr
    custom = lambda p: (p._media_format.set_format(tr("Benutzerdefiniert (mm)")),
                        p._media_format.set_custom_size(150, 200))
    w, h = run(custom)                         # custom size resizes
    assert abs(w-150) <= 1 and abs(h-200) <= 1
    w, h = run(lambda p: p._media_format.set_format("A5  (148x210mm)"))
    assert abs(w-148) <= 1 and abs(h-210) <= 1


def test_crop_mark_geometry():
    segs = _crop_mark_segments([(100, 100, 300, 500)])    # mx=200, corners 100/300
    assert len(segs) == 16, f"expected 16 (8 corner + 8 centre), got {len(segs)}"
    top = [s for s in segs if abs(s[1]-s[3]) < 0.01 and s[1] > 500]   # horizontal centre marks
    centres = sorted(set(round((s[0]+s[2])/2, 1) for s in top))
    assert len(centres) == 2
    d_corner = centres[0] - 100; d_each = centres[1] - centres[0]
    assert d_corner < d_each, "centre marks must be closer to corners than to each other"


def test_crop_marks_accept_iterators_and_reject_missing_bleed_rectangles():
    rects = [(0, 0, 100, 100), (120, 0, 220, 100)]
    assert _crop_mark_segments(iter(rects)) == _crop_mark_segments(rects)
    try:
        _crop_mark_segments(rects, bleed_rects=[rects[0]])
    except ValueError:
        pass
    else:
        raise AssertionError('missing bleed rectangle silently dropped marks')


def test_registration_marks_refuse_stock_that_only_fits_corner_ticks():
    from tools.panels._cropmarks import _trim_mark_segments

    piece = (0, 0, 100, 100)
    stock = (-2, -2, 102, 102)
    try:
        _trim_mark_segments(piece, piece, stock, 'registration')
    except ValueError as exc:
        assert 'Passkreuze' in str(exc)
    else:
        raise AssertionError('missing registration crosses were accepted')
    # Imposition may omit tight piece marks to keep neighbouring artwork clear.
    assert len(_trim_mark_segments(piece, piece, stock, 'registration', strict=False)) == 8


def _qpix_to_pil(pm):
    from PyQt6.QtGui import QImage
    img = pm.toImage().convertToFormat(QImage.Format.Format_RGB32)
    b = img.bits(); b.setsize(img.sizeInBytes())
    return Image.frombytes("RGBA", (img.width(), img.height()), bytes(b), "raw", "BGRA").convert("RGB")


def test_crop_format_applies_per_page():
    """A Format picked from the dropdown means "make every page this size". With
    mixed page sizes the run used to apply the *previewed* page's millimetres to
    all of them, so the other pages came out a different size and off-centre."""
    from tools.i18n import tr
    _open(FX["mixed"])
    p = CropResizePanel(); p.apply_all.setChecked(True)
    p._crop_format.set_format(tr("Wie Blattgröße"))
    p._crop_scale.setCurrentIndex(p._crop_scale.findData("fit"))
    p._media_format.set_format("A5  (148x210mm)")
    out = os.path.join(_TMP, "crop_fmt.pdf")
    p.save_pdf = lambda *a, **k: out; p.open_result = lambda path, t="": None
    _sync_async(p)
    p._run_action()
    d = pdfium.PdfDocument(out)
    try:
        for i in range(3):
            w, h = d[i].get_width()/MM, d[i].get_height()/MM
            assert abs(w-148) < 1 and abs(h-210) < 1, f"page {i+1} is {w:.0f}x{h:.0f} mm, not A5"
    finally:
        d.close()
    for i in range(3):
        L, R, B, Tp = _ink_margins(out, i)
        assert abs(L-R) < 0.4 and abs(B-Tp) < 0.4, f"page {i+1} not centred"
    # a manual crop margin cuts the chosen media sheet
    p2 = CropResizePanel(); p2.apply_all.setChecked(True)
    p2._media_format.set_format("A5  (148x210mm)"); p2.ct.setValue(30.0)
    out2 = os.path.join(_TMP, "crop_fmt2.pdf")
    p2.save_pdf = lambda *a, **k: out2; p2.open_result = lambda path, t="": None
    _sync_async(p2)
    p2._run_action()
    d = pdfium.PdfDocument(out2); h = d[0].get_height()/MM; d.close()
    assert abs(h - (297-30-43.5)) < 1, f"manual margin ignored (height {h:.0f} mm)"


def test_mediabox_scales_by_percent_mm_and_standard_size():
    from tools.i18n import tr
    _open(FX["normal"])                       # A4 210 x 297 mm
    panel = CropResizePanel()
    try:
        panel._media_format.set_format("A5  (148x210mm)")
        pm, _info = panel._render_preview(400, 500, 1)
        assert pm is not None
        expected = 100.0 * ((148 * 210) / (210 * 297)) ** 0.5
        assert abs(panel._media_pct.value() - expected) < .5, panel._media_pct.value()

        panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._media_format.set_custom_size(105, 148.5)
        panel._render_preview(400, 500, 1)
        assert abs(panel._media_pct.value() - 50) < .5, panel._media_pct.value()

        panel._media_pct.setValue(40.0)
        panel._render_preview(400, 500, 1)
        assert panel._media_target == ("percent", 0.4)
        assert abs(panel._media_format.width_mm.value() - 84) < .2
        assert abs(panel._media_format.height_mm.value() - 118.8) < .2
        out = os.path.join(_TMP, "media_pct.pdf")
        panel.apply_all.setChecked(True)
        panel.save_pdf = lambda *a, **k: out
        panel.open_result = lambda *a, **k: None
        _sync_async(panel)
        panel._run_action()
        page = PdfReader(out).pages[0]
        assert abs(float(page.mediabox.width) / MM - 84) < .5
        assert abs(float(page.mediabox.height) / MM - 118.8) < .5
        assert abs(float(page.cropbox.width) / MM - 84) < .5
    finally:
        _dispose(panel)


def test_mediabox_frames_the_cropbox_and_previews_it():
    import pikepdf
    from tools.i18n import tr
    _open(FX["normal"])
    panel = CropResizePanel()
    try:
        panel._media_format.set_format("A5  (148x210mm)")
        panel._crop_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._crop_format.set_custom_size(100, 150)
        pm, info = panel._render_preview(400, 500, 1)
        assert pm is not None and all(name in info for name in
                                      ("MediaBox", "CropBox", "BleedBox"))
        out = os.path.join(_TMP, "media_crop.pdf")
        panel.save_pdf = lambda *a, **k: out
        panel.open_result = lambda *a, **k: None
        _sync_async(panel)
        panel._run_action()
        with pikepdf.open(out) as pdf:
            page = pdf.pages[0]
            media = [float(v) / MM for v in page.mediabox]
            crop = [float(v) / MM for v in page.cropbox]
            bleed = [float(v) / MM for v in page.bleedbox]
            assert all(abs(a - b) < .1 for a, b in zip(media, (0, 0, 148, 210)))
            assert all(abs(a - b) < .1 for a, b in zip(crop, (0, 0, 148, 210)))
            assert all(abs(a - b) < .1 for a, b in zip(bleed, (24, 30, 124, 180)))
    finally:
        _dispose(panel)


def test_sheet_fields_follow_the_browsed_page_and_clear_stale_orientation():
    from tools.i18n import tr
    from tools.render.region import page_size_pt

    state = _open(FX["mixed"])
    panel = CropResizePanel()
    try:
        panel.apply_all.setChecked(True)
        panel._render_preview(320, 420, 1)
        panel._page_bar.setValue(1)
        pw, ph = page_size_pt(FX["mixed"], 1)
        panel._media_format.set_format("A5")
        panel._media_format.landscape.setChecked(True)
        panel._media_pct.setValue(40)
        assert state.current_page == 0
        assert not panel._media_format.landscape.isChecked()
        w, h = panel._media_format.target_size_pt()
        assert abs(w - pw * .4) < .2 and abs(h - ph * .4) < .2

        # Edit a reflected millimetre field: it becomes an absolute size
        # with the same axes, not a swap caused by an earlier preset.
        panel._media_format.width_mm.setValue(125)
        _, target = panel._media_target
        assert abs(target[0] / MM - 125) < .01
        assert abs(target[1] - h) < .01
        panel._media_format.set_format("A5")
        assert abs(panel.ct.value() - (ph / MM - 210) / 2) < .01
    finally:
        _dispose(panel)


def test_crop_defaults_preserve_declared_bleed_and_editable_fields():
    import pikepdf
    from reportlab.pdfgen import canvas

    source = os.path.join(_TMP, "unchanged_press_form.pdf")
    form = canvas.Canvas(source, pagesize=(200, 300))
    form.acroForm.textfield(name="name", value="copy", x=38, y=130)
    form.showPage()
    form.save()
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        pdf.pages[0].BleedBox = [10, 10, 190, 290]
        pdf.pages[0].TrimBox = [20, 20, 180, 280]
        pdf.save(source)

    _open(source)
    panel = CropResizePanel()
    try:
        out = os.path.join(_TMP, "unchanged_press_copy.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        _sync_async(panel)
        panel._run_action()
        with pikepdf.open(out) as pdf:
            page = pdf.pages[0]
            assert list(page.BleedBox) == [10, 10, 190, 290]
            assert all(abs(float(a) - b) < .001 for a, b in zip(
                page.TrimBox, (10 + 3 * MM, 10 + 3 * MM, 190 - 3 * MM, 290 - 3 * MM)))
            assert pdf.Root.AcroForm.Fields[0].objgen == page.obj.Annots[0].objgen
    finally:
        _dispose(panel)


def test_cropbox_fixed_and_custom_sizes_stay_inside_mediabox():
    import pikepdf
    from tools.i18n import tr
    _open(FX["normal"])                       # A4 210 x 297 mm
    panel = CropResizePanel()
    try:
        panel._crop_format.set_format("A5  (148x210mm)")
        pm, info = panel._render_preview(400, 500, 1)
        assert pm is not None and "CropBox" in info and "MediaBox" in info
        assert panel._crop_target[0] == "size"
        assert panel._crop_scale.isEnabled()

        panel._crop_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._crop_format.set_custom_size(100, 150)
        pm, _info = panel._render_preview(400, 500, 1)
        assert pm is not None

        panel._crop_format.set_format("A3  (297x420mm)")
        pm, info = panel._render_preview(400, 500, 1)
        assert pm is None and "BleedBox" in info and "Blattgröße" in info

        panel._crop_format.set_format("A5  (148x210mm)")
        out = os.path.join(_TMP, "crop_format_inside_media.pdf")
        panel.save_pdf = lambda *a, **k: out
        panel.open_result = lambda *a, **k: None
        _sync_async(panel)
        panel._run_action()
        with pikepdf.open(out) as pdf:
            page = pdf.pages[0]
            media = [float(v) / MM for v in page.mediabox]
            crop = [float(v) / MM for v in page.cropbox]
            bleed = [float(v) / MM for v in page.bleedbox]
            assert all(abs(a - b) < .1 for a, b in zip(media, (0, 0, 210, 297)))
            assert all(abs(a - b) < .1 for a, b in zip(crop, (0, 0, 210, 297)))
            assert all(abs(a - b) < .1 for a, b in zip(bleed, (31, 43.5, 179, 253.5)))
            assert all(abs(float(a) / MM - b) < .1 for a, b in zip(
                page.trimbox, (34, 46.5, 176, 250.5)))

        # Editing the MediaBox Ränder drops the format preset, not the CropBox.
        panel.cl2.setValue(5)
        assert panel._media_target is None
        assert panel._media_format.current_text() == tr("Wie Vorlage")
        assert panel._crop_target is not None
    finally:
        _dispose(panel)


def test_bleedbox_width_and_height_fields_grow_and_shrink_the_bleedbox():
    import pikepdf
    from tools.i18n import tr
    _open(FX["normal"])
    panel = CropResizePanel()
    try:
        # A chosen BleedBox smaller than the sheet leaves the size fields room
        # to grow it back towards the sheet edge.
        panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._media_format.set_custom_size(220, 307)
        panel._crop_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._crop_format.set_custom_size(210, 297)
        assert all(panel._bleed_size[0].value() == 210
                   for _ in (0,)) and panel._bleed_size[1].value() == 297
        out = os.path.join(_TMP, "bleedbox_size.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        for dims, size, bleed in (((216, 303), "216 × 303", (2, 2, 218, 305)),
                                  ((204, 291), "204 × 291", (8, 8, 212, 299))):
            for field, value in zip(panel._bleed_size, dims):
                field.setValue(value)
            pm, info = panel._render_preview(400, 500, 1)
            assert pm is not None and "BleedBox" in info
            assert size in panel.sheet.size_label.text()
            _sync_async(panel)
            panel._run_action()
            with pikepdf.open(out) as pdf:
                written = [float(v) / MM for v in pdf.pages[0].bleedbox]
            assert all(abs(a - b) < .01 for a, b in zip(written, bleed)), written
        panel._reset.click()
        assert (panel._bleed_size[0].value(),
                panel._bleed_size[1].value()) == (210, 297)
        # Size fields alone also make the content follow the BleedBox, even
        # while the format is Unchanged.
        panel._bleed_size[0].setValue(204)
        panel._bleed_size[1].setValue(291)
        assert panel._crop_scale.isEnabled()
        assert panel._press_settings().crop_scale == "fit"
        pm, _info = panel._render_preview(400, 500, 1)
        assert pm is not None
        # With the base area equal to the sheet there is no room to grow:
        # the BleedBox stops at the sheet instead of running past it.
        panel._bleed_size[0].setValue(216)
        panel._bleed_size[1].setValue(303)
        pm, info = panel._render_preview(400, 500, 1)
        assert pm is None and "BleedBox" in info
    finally:
        _dispose(panel)


def test_bleedbox_size_fields_adjust_the_declared_bleedbox_when_unchanged():
    import pikepdf
    from tools.i18n import tr
    from tools.pagebox import transform_rect
    source = os.path.join(_TMP, "declared_bleed_size.pdf")
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(96 * MM, 67 * MM))
        page.obj["/BleedBox"] = pikepdf.Array([v * MM for v in (2.5, 3, 93.5, 64)])
        page.obj["/TrimBox"] = pikepdf.Array([v * MM for v in (3.5, 4, 92.5, 63)])
        pdf.save(source)

    _open(source)
    panel = CropResizePanel()
    try:
        panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._media_format.set_custom_size(116, 87)
        pm, _ = panel._render_preview(400, 500, 1)
        assert pm is not None
        assert tuple(field.value() for field in panel._bleed_size) == (91, 61)
        assert panel.trim.size_label.text() == "85 × 55 mm"
        panel.nup.button.setChecked(True)
        pm, _ = panel._render_preview(400, 500, 1)
        assert pm is not None and panel._showing_nup_sheet()
        assert panel.sheet.size_label.text() == "91 × 61 mm"
        assert panel.trim.size_label.text() == "85 × 55 mm"
        panel.nup.button.setChecked(False)
        out = os.path.join(_TMP, "declared_bleed_size_out.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        _sync_async(panel)
        panel._run_action()
        with pikepdf.open(out) as pdf:
            page = pdf.pages[0]
            for box, expected in ((page.mediabox, (0, 0, 116, 87)),
                                  (page.bleedbox, (12.5, 13, 103.5, 74)),
                                  (page.trimbox, (15.5, 16, 100.5, 71))):
                assert all(abs(float(a) / MM - b) < .01 for a, b in zip(box, expected))
        for dims, size, bleed in (((90, 60), "90 × 60", (3, 3.5, 93, 63.5)),
                                  ((92, 62), "92 × 62", (2, 2.5, 94, 64.5))):
            for field, value in zip(panel._bleed_size, dims):
                field.setValue(value)
            assert panel._crop_format.is_custom()
            assert (panel._crop_format.width_mm.value(),
                    panel._crop_format.height_mm.value()) == dims
            panel._crop_scale.setCurrentIndex(panel._crop_scale.findData("stretch"))
            with patch.object(panel, "_render_sheet", wraps=panel._render_sheet) as draw:
                pm, info = panel._render_preview(400, 500, 1)
            assert pm is not None and "BleedBox" in info
            assert size in panel.sheet.size_label.text()
            guide, _, placement, _ = draw.call_args.args[-2]
            artwork = transform_rect(tuple(v * MM for v in (2.5, 3, 93.5, 64)), placement)
            assert all(abs(a - b) < .001 for a, b in zip(guide, artwork))
            bleed = tuple(v + 10 for v in bleed)
            panel._run_action()
            with pikepdf.open(out) as pdf:
                page = pdf.pages[0]
                written = [float(v) / MM for v in page.bleedbox]
                assert all(abs(a - b) < .01 for a, b in zip(written, bleed)), written
                trim = [float(v) / MM for v in page.trimbox]
                assert all(abs(a - b) < .01 for a, b in zip(
                    trim, (bleed[0] + 3, bleed[1] + 3, bleed[2] - 3, bleed[3] - 3)))
    finally:
        _dispose(panel)


def test_bleedbox_size_fields_stay_in_sync_with_the_format_selector():
    from PyQt6.QtCore import QLocale
    from PyQt6.QtWidgets import QDoubleSpinBox
    from tools.i18n import tr
    _open(FX["normal"])
    panel = CropResizePanel()
    try:
        panel._crop_format.set_format("A5  (148x210mm)")
        assert (panel._bleed_size[0].value(),
                panel._bleed_size[1].value()) == (148, 210)
        pm, info = panel._render_preview(400, 500, 1)
        assert pm is not None and "BleedBox 148 × 210 mm" in info
        width = panel._bleed_size[0]
        width.setLocale(QLocale("de_DE"))
        assert width.text() == "148 mm" and panel._crop_format.current_text().startswith("A5")
        width.setValue(147.5)
        assert width.text() == "148 mm" and not panel._crop_format.is_custom()
        width.setValue(147)
        assert width.text() == "147 mm" and panel._crop_format.is_custom()
        assert panel.sheet.body.findChildren(QDoubleSpinBox) == list(panel._bleed_size)
        panel._crop_format.landscape.setChecked(True)
        assert tuple(field.value() for field in panel._bleed_size) == (210, 147)
        width.setValue(205)
        assert panel._crop_target == ("size", (205 * MM, 147 * MM))

        panel._crop_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._crop_format.set_custom_size(180, 260)
        assert (panel._bleed_size[0].value(),
                panel._bleed_size[1].value()) == (180, 260)
        pm, info = panel._render_preview(400, 500, 1)
        assert pm is not None and "BleedBox 180 × 260 mm" in info

        # Editing a size field writes it back to the custom format, so the
        # selector and the fields cannot drift apart.
        panel._bleed_size[0].setValue(170)
        assert panel._crop_format.is_custom()
        assert panel._crop_format.width_mm.value() == 170
        assert panel._crop_format.height_mm.value() == 260
        assert panel._crop_target == ("size", (170 * MM, 260 * MM))

        panel._crop_format.set_format(tr("Wie Blattgröße"))
        panel._render_preview(400, 500, 1)
        assert (panel._bleed_size[0].value(),
                panel._bleed_size[1].value()) == (210, 297)
        panel._crop_format.set_format(tr("Unverändert"))
        panel._render_preview(400, 500, 1)
        assert (panel._bleed_size[0].value(),
                panel._bleed_size[1].value()) == (210, 297)
    finally:
        _dispose(panel)


def test_trimbox_size_fields_stay_in_sync_with_the_format_selector():
    from PyQt6.QtWidgets import QDoubleSpinBox

    _open(FX["normal"])
    panel = CropResizePanel()
    try:
        assert panel._render_preview(400, 500, 1)[0] is not None
        assert tuple(field.value() for field in panel._trim_size) == (204, 291)
        settings = panel._press_settings()
        assert settings.trim_size is None
        assert all(abs(edge - 3 * MM) < .001 for edge in settings.trim)
        assert panel.trim.body.findChildren(QDoubleSpinBox) == list(panel._trim_size)

        panel._trim_format.set_format("A5  (148x210mm)")
        assert tuple(field.value() for field in panel._trim_size) == (148, 210)
        panel._trim_format.landscape.setChecked(True)
        assert tuple(field.value() for field in panel._trim_size) == (210, 148)

        panel._trim_size[0].setValue(205)
        assert panel._trim_format.is_custom()
        assert not panel._trim_format.landscape.isChecked()
        assert tuple(field.value() for field in panel._trim_size) == (205, 148)
        with patch.object(panel, "_render_sheet", wraps=panel._render_sheet) as draw:
            preview, info = panel._render_preview(400, 500, 1)
        assert preview is not None, info
        bleed, trim = draw.call_args.args[-2][:2]
        assert abs((trim[2] - trim[0]) - 205 * MM) < .01
        assert abs((trim[3] - trim[1]) - 148 * MM) < .01
        assert abs(trim[0] + trim[2] - bleed[0] - bleed[2]) < .01
        assert abs(trim[1] + trim[3] - bleed[1] - bleed[3]) < .01

        panel._reset.click()
        assert not panel._trim_format.is_custom()
        assert panel._press_settings().trim_size is None
        assert panel._render_preview(400, 500, 1)[0] is not None
        assert tuple(field.value() for field in panel._trim_size) == (204, 291)
    finally:
        _dispose(panel)


def test_crop_preview_paints_the_bleedbox_by_default_and_without_trim_overlap():
    _open(FX["normal"])
    panel = CropResizePanel()
    try:
        with patch.object(crop_resize, "paint_boxes",
                          wraps=crop_resize.paint_boxes) as paint:
            pm, _info = panel._render_preview(400, 500, 1)
            assert pm is not None
            boxes = paint.call_args.args[-1]
            assert "BleedBox" in boxes
            assert "TrimBox" in boxes and boxes["TrimBox"] != boxes["BleedBox"]

        for field, value in zip(panel._trim_size, (210, 297)):
            field.setValue(value)
        with patch.object(crop_resize, "paint_boxes",
                          wraps=crop_resize.paint_boxes) as paint:
            pm, _info = panel._render_preview(400, 500, 1)
            assert pm is not None
            boxes = paint.call_args.args[-1]
            assert "BleedBox" in boxes and "TrimBox" not in boxes
    finally:
        _dispose(panel)


def test_bleedbox_size_fields_scale_content_into_resized_box():
    from tools.panels._press_boxes import PressBoxes
    boxes = PressBoxes((10, 10, 10, 10), (0, 0, 0, 0), "actual", (0, 0), None,
                       crop_scale="fit")
    bleed, _trim, matrix, _marks = boxes.layout(
        100, 100, 200, 400, origin=(0, 0), source_offset=(0, 0))
    assert bleed == (10, 10, 90, 90)
    assert abs(matrix[0] - .2) < 1e-9 and abs(matrix[3] - .2) < 1e-9
    assert (matrix[4], matrix[5]) == (30, 10)


def test_cropbox_content_scaling_modes():
    from tools.i18n import tr
    from tools.panels._press_boxes import PressBoxes
    cases = {
        "stretch": ((.5, .25), (0, 0)),
        "fit": ((.25, .25), (25, 0)),
        "cut": ((.5, .5), (0, -50)),
    }
    for mode, (scales, offset) in cases.items():
        boxes = PressBoxes((0, 0, 0, 0), (0, 0, 0, 0), "actual", (0, 0), None,
                           crop_scale=mode)
        _bleed, _trim, matrix, _marks = boxes.layout(
            100, 100, 200, 400, origin=(0, 0), source_offset=(0, 0))
        assert (matrix[0], matrix[3]) == scales, (mode, matrix)
        assert (matrix[4], matrix[5]) == offset, (mode, matrix)

    _open(FX["framed"])                        # ink reaches every edge
    panel = CropResizePanel()
    try:
        panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._media_format.set_custom_size(100, 100)
        panel._crop_format.set_format("Benutzerdefiniert (mm)")
        panel._crop_format.set_custom_size(100, 100)
        margins = {}
        for mode in ("fit", "cut", "stretch"):
            panel._crop_scale.setCurrentIndex(panel._crop_scale.findData(mode))
            out = os.path.join(_TMP, f"crop_scale_{mode}.pdf")
            panel.save_pdf = lambda *a, out=out, **k: out
            panel.open_result = lambda *a, **k: None
            _sync_async(panel)
            panel._run_action()
            left, right, bottom, top = _ink_margins(out)
            margins[mode] = (left, right, bottom, top)
        assert margins["fit"][0] > 5 and margins["fit"][1] > 5, margins["fit"]
        assert margins["cut"][0] < 1 and margins["cut"][1] < 1, margins["cut"]
        assert margins["stretch"][0] < 1 and margins["stretch"][1] < 1, margins["stretch"]
        assert all(v < 1 for v in margins["stretch"]), margins["stretch"]
    finally:
        _dispose(panel)


def test_cropbox_unchanged_default_and_same_as_mediabox_scaling():
    from tools.i18n import tr
    _open(FX["framed"])
    panel = CropResizePanel()
    try:
        assert panel._crop_format.current_text() == tr("Unverändert")
        assert panel._crop_target is None
        assert not panel._crop_scale.isEnabled()
        panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel._media_format.set_custom_size(210, 150)

        # Same as MediaBox scales the content into the sheet using the chosen
        # mode. The source is framed edge to edge on a different aspect ratio.
        panel._crop_format.set_format(tr("Wie Blattgröße"))
        assert panel._crop_target == ("media", None)
        assert panel._crop_scale.isEnabled()
        results = {}
        for mode in ("fit", "cut", "stretch"):
            panel._crop_scale.setCurrentIndex(panel._crop_scale.findData(mode))
            out = os.path.join(_TMP, f"crop_same_media_{mode}.pdf")
            panel.save_pdf = lambda *a, out=out, **k: out
            _sync_async(panel)
            panel._run_action()
            results[mode] = _ink_margins(out)
        assert results["fit"][0] > 5 and results["fit"][1] > 5, results["fit"]
        assert results["cut"][0] < 1 and results["cut"][1] < 1, results["cut"]
        assert all(v < 1 for v in results["stretch"]), results["stretch"]
    finally:
        _dispose(panel)


def test_enter_commits_typed_sheet_size_before_running():
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from tools.i18n import tr
    from tests.support import _app

    _open(FX["framed"])
    panel = CropResizePanel()
    panel.resize(1000, 740)
    panel.show()
    try:
        panel._media_format.set_format(tr("Benutzerdefiniert (mm)"))
        panel.media.button.click()
        _app.processEvents()
        width = panel._media_format.width_mm
        width.setFocus()
        width.lineEdit().selectAll()
        QTest.keyClicks(width, "100")
        out = os.path.join(_TMP, "enter_sheet_size.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        QTest.keyClick(width, Qt.Key.Key_Return)
        assert _wait_for(lambda: os.path.exists(out) and not panel._async_running)
        assert abs(width.value() - 100) < .01
        page = PdfReader(out).pages[0]
        assert abs(float(page.mediabox.width) / MM - 100) < .5
        assert abs(float(page.mediabox.height) / MM - 297) < .5
    finally:
        _dispose(panel)


def test_crop_rejects_over_trim():
    """Trimming away more than the page must be reported, not clamped to a 1 pt
    page with the content dumped somewhere off it."""
    _open(FX["framed"])
    p = CropResizePanel(); p.apply_all.setChecked(True)
    p.cl2.setValue(150.0); p.cr.setValue(150.0)          # 300 mm off a 210 mm page
    p.save_pdf = lambda *a, **k: os.path.join(_TMP, "never2.pdf")
    p.open_result = lambda path, t="": None
    try:
        _sync_async(p)
        p._run_action()
        raise AssertionError("no error for trimming away the whole page")
    except ValueError:
        pass
    pm, info = p._render_preview(400, 400, 1.0)
    assert pm is None and "Seite" in info, f"preview should explain the problem, got {info!r}"


def test_mediabox_scale_shows_added_whitespace():
    """Enlarging the MediaBox adds white paper around the artwork; the preview
    has to paint that area as paper, not as the dark canvas colour."""
    _open(FX["normal"])
    p = CropResizePanel(); p.apply_all.setChecked(True)
    p._media_format.set_format("Benutzerdefiniert (mm)")
    p._media_format.set_custom_size(300, 420)
    pm, _ = p._render_preview(500, 650, 1.0)
    im = _qpix_to_pil(pm); px = im.load()
    probe = px[6, im.height // 2]
    assert min(probe) > 200, f"added margin is {probe}, expected white paper"


def test_crop_leaves_consistent_boxes():
    """The Crop tool must not leave the old CropBox/Rotate behind: that is what
    handed N-Up a page whose declared box no longer matched its content."""
    import pikepdf
    _open(FX["framed_cropbox"])
    p = CropResizePanel(); p.apply_all.setChecked(True)
    for w, v in ((p.ct, 5.0), (p.cb2, 5.0), (p.cl2, 5.0), (p.cr, 5.0)): w.setValue(v)
    out = os.path.join(_TMP, "crop_boxes.pdf")
    p.save_pdf = lambda *a, **k: out; p.open_result = lambda path, t="": None
    _sync_async(p)
    p._run_action()
    with pikepdf.open(out) as pdf:
        pg = pdf.pages[0]
        mb = [float(v) / MM for v in pg.mediabox]
        cb = [float(v) / MM for v in pg.cropbox]
        assert mb == cb, f"CropBox {cb} left inconsistent with MediaBox {mb}"
        assert int(pg.obj.get("/Rotate", 0)) == 0
        assert abs(float(pg.trimbox[0]) / MM - 3) < .01
        # MediaBox has the 5 mm Ränder cut off the visible 190x277 mm source;
        # CropBox starts equal to MediaBox.
        assert abs((mb[2]-mb[0]) - 180) < 1 and abs((mb[3]-mb[1]) - 267) < 1, mb
    # and the cropped file now goes through N-Up centred
    out2, _ = _nup(out, margins=20.0, name="crop_then_nup.pdf")
    L, R, B, Tp = _ink_margins(out2)
    assert abs(L-R) < 0.4 and abs(B-Tp) < 0.4, f"crop→N-Up not centred: {L:.2f} {R:.2f} {B:.2f} {Tp:.2f}"


def test_crop_trims_the_edge_you_see():
    """On a /Rotate 90 page, "5 mm from the left" must come off the left edge as
    displayed — the maths used to run in unrotated MediaBox space, so it took the
    millimetres off the wrong side."""
    _open(FX["framed_rot90"])
    d = pdfium.PdfDocument(FX["framed_rot90"]); w0, h0 = d[0].get_width(), d[0].get_height(); d.close()
    p = CropResizePanel(); p.apply_all.setChecked(True)
    p.cl2.setValue(30.0)                                  # 30 mm off the left
    out = os.path.join(_TMP, "crop_rot.pdf")
    p.save_pdf = lambda *a, **k: out; p.open_result = lambda path, t="": None
    _sync_async(p)
    p._run_action()
    d = pdfium.PdfDocument(out); w1, h1 = d[0].get_width(), d[0].get_height(); d.close()
    assert abs(w1 - (w0 - 30*MM)) < 1 and abs(h1 - h0) < 1, \
        f"expected {w0-30*MM:.0f}x{h0:.0f}, got {w1:.0f}x{h1:.0f}"
    # the frame's left edge is gone, the other three are still there
    L, R, B, Tp = _ink_margins(out)
    assert R < 0.5 and B < 0.5 and Tp < 0.5, f"wrong edges trimmed: {L:.2f} {R:.2f} {B:.2f} {Tp:.2f}"


def test_crop_format_can_be_landscape():
    """Querformat turns the chosen sheet, in Crop/Scale as in N-Up. It lives on
    the shared format widget, so neither tool can have it without the other."""
    def sheet(landscape):
        _open(FX["framed"])
        p = CropResizePanel(); p.log.log = lambda *a, **k: None
        p._media_format.set_format("A5  (148x210mm)")
        p._media_format.landscape.setChecked(landscape)
        out = os.path.join(_TMP, f"crop_landscape_{landscape}.pdf")
        p.save_pdf = lambda *a, **k: out
        cap = {}
        p.open_result = lambda path, t="": cap.update(p=path)
        _sync_async(p)
        p._run_action()
        d = pdfium.PdfDocument(cap.get("p", out))
        w, h = d[0].get_width(), d[0].get_height()
        d.close()
        return w, h

    pw, ph = sheet(False)
    lw, lh = sheet(True)
    assert ph > pw, f"A5 upright should be portrait, got {pw:.0f}x{ph:.0f}"
    assert lw > lh, f"Querformat should give landscape, got {lw:.0f}x{lh:.0f}"
    assert abs(lw - ph) < 1 and abs(lh - pw) < 1, \
        "Querformat did something other than swap the two sides"


def test_querformat_is_off_for_entries_that_are_not_a_sheet():
    """'Wie Vorlage' in Crop and 'Wie Quellseite × Raster' in N-Up are not paper,
    so there is nothing to turn and the box says so."""
    from tools.i18n import tr
    c = CropResizePanel()
    c._media_format.set_format(tr("Wie Vorlage"))
    assert not c._media_format.landscape.isEnabled()
    c._media_format.set_format("A4  (210x297mm)")
    assert c._media_format.landscape.isEnabled()

    c.nup.button.setChecked(True)
    c.out_fmt.set_format(tr("Wie Quellseite × Raster  (automatisch)"))
    assert not c.out_fmt.landscape.isEnabled()
    c.out_fmt.set_format("A4  (210x297mm)")
    assert c.out_fmt.landscape.isEnabled()


def test_a_format_is_effective_without_reading_page_geometry():
    """An immediate export honours the chosen MediaBox format without needing
    a cold page's geometry read — it is an absolute target, not a crop recipe."""
    _open(FX["normal"])
    panel = CropResizePanel()
    panel.log.log = lambda *a, **k: None
    original = crop_resize.page_size_pt

    def blocked(path, index):
        raise AssertionError("a format export must not read page geometry")

    crop_resize.page_size_pt = blocked
    try:
        panel._media_format.set_format("A5  (148x210mm)")
        out = os.path.join(_TMP, "crop_pending_format_out.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        _sync_async(panel)
        panel._run_action()
        page = PdfReader(out).pages[0]
        assert abs(float(page.mediabox.width) / MM - 148) < 1
        assert abs(float(page.mediabox.height) / MM - 210) < 1
    finally:
        crop_resize.page_size_pt = original
        panel.deleteLater()


def test_the_preview_fits_the_pane_it_is_drawn_for():
    """The preview drew the ghost of the original page beside the new one but
    scaled only the new one to fit, so anything cropped away produced a pixmap
    larger than the pane.

    That was not merely clipped. A QLabel showing a pixmap reports it as the
    label's minimum size, so the oversized render dragged the label — and the
    pane — out with it, and the pane's resize brought the render straight back
    round with more room to overflow into. One margin typed into Crop took an
    889x761 label and a 526x745 render to 2638x3729 and 3958x5597 within thirty
    turns of the event loop, by which point nothing of the preview was on
    screen. Which is what "it doesn't show a preview" looked like.
    """
    _open(FX["normal"])
    p = CropResizePanel()
    avail_w, avail_h = 500, 650
    cases = {
        "unchanged":  lambda: None,
        "cropped":    lambda: (p.ct.setValue(40.0), p.cl2.setValue(30.0)),
        "extended":   lambda: [w.setValue(-20.0) for w in (p.ct, p.cb2, p.cl2, p.cr)],
    }
    for name, setup in cases.items():
        for w in (p.ct, p.cb2, p.cl2, p.cr): w.setValue(0.0)
        setup()
        pm, _info = p._render_preview(avail_w, avail_h, 1.0)
        assert pm is not None, f"{name}: no preview at all"
        assert pm.width() <= avail_w and pm.height() <= avail_h, \
            f"{name}: {pm.width()}x{pm.height()} does not fit {avail_w}x{avail_h}"
    return f"{len(cases)} states, all inside the pane"


def test_an_oversized_preview_does_not_drag_the_pane_out_with_it():
    """The other half of the same fault, and the half that made it runaway.

    A QLabel showing a pixmap reports that pixmap as its minimum size. So a
    render wider than the pane grew the label, which grew the pane, whose
    resizeEvent refreshed the preview with more room, which produced a wider
    render again — and around. The pixmap must not get a say in how big the
    label is; it is clipped to the space there is, which is also what zooming
    past the pane should do.
    """
    from tests.support import _app, _spin
    _open(FX["normal"])
    p = CropResizePanel(); p.resize(1200, 800); p.show()
    _spin(20)
    label = p._pane.label
    started = (label.width(), label.height())
    assert started[0] > 100 and started[1] > 100, f"the pane never opened: {started}"

    # Zoom well past the pane — the deliberate way to get a pixmap bigger than
    # the label — and then let the event loop settle.
    p._pane._set_zoom(6.0)
    _spin(40)
    _app.processEvents()
    grew = (label.width(), label.height())
    assert grew == started, \
        f"the label followed its pixmap out: {started} -> {grew}"
    assert label.pixmap().width() > label.width(), \
        "the test never produced an oversized render"
    return f"6x zoom, label still {started[0]}x{started[1]}"


def _numbered_pdf(name, n):
    """A document whose pages say which page they are, so the output can be
    checked against the page that was actually asked for."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    path = os.path.join(_TMP, name)
    c = canvas.Canvas(path, pagesize=A4)
    for i in range(n):
        c.setFont("Helvetica", 90)
        c.drawCentredString(300, 400, f"P{i+1}")
        c.showPage()
    c.save()
    return path


def test_cropping_follows_the_page_manager_after_pages_are_deleted():
    """The tool measures and writes against the flattened view of the document
    — the page manager's order, not the file on disk — but it picked its pages
    by their *original* number in that file. The two agree only while the view
    is untouched, which is why this worked most of the time.

    Delete the first five pages of eight and the run went looking for pages 5,
    6 and 7 of a document that now had three. Nothing matched, nothing was
    cropped, and the file it saved was a copy of its input.
    """
    from tools.app_state import AppState
    src = _numbered_pdf("del_src.pdf", 8)
    _open(src)
    model = AppState.get().page_model
    model.selected = {model.order[i] for i in range(5)}
    model.delete_selected()
    assert len(model.order) == 3, "fixture did not delete what it meant to"

    p = CropResizePanel(); p.log.log = lambda *a, **k: None
    p.apply_all.setChecked(False)
    model.selected = set(model.order)
    p._media_format.set_format("A5  (148x210mm)")

    out = os.path.join(_TMP, "del_out.pdf")
    p.save_pdf = lambda *a, **k: out
    p.open_result = lambda *a, **k: None
    _sync_async(p)
    p._run_action()

    sizes = [(round(float(pg.mediabox.width) / MM),
              round(float(pg.mediabox.height) / MM))
             for pg in PdfReader(out).pages]
    assert len(sizes) == 3, f"expected the three surviving pages, got {sizes}"
    for w, h in sizes:
        assert abs(w - 148) <= 1 and abs(h - 210) <= 1, \
            f"a page came out {w}x{h}mm — the run left the file untouched"
    return "all three surviving pages cropped, none skipped"


def test_cropping_acts_on_the_page_that_is_selected_not_the_one_beneath_it():
    """Worse than doing nothing: with the pages reordered, picking a page
    cropped a different one and said it had succeeded.

    Reverse a six-page document and select what is now the first page — the
    original page 6. The run took its number, 5, and applied it to position 5
    of the displayed document, which is the original page 1. The wrong page
    came back resized, the right one untouched, and the log said one page had
    been processed.
    """
    from tools.app_state import AppState
    from tests.support import _page_labels
    src = _numbered_pdf("reorder_src.pdf", 6)
    _open(src)
    model = AppState.get().page_model
    model.order.reverse()
    model.selected = {model.order[0]}          # displayed first = original P6

    p = CropResizePanel(); p.log.log = lambda *a, **k: None
    p.apply_all.setChecked(False)
    p._media_format.set_format("A5  (148x210mm)")
    out = os.path.join(_TMP, "reorder_out.pdf")
    p.save_pdf = lambda *a, **k: out
    p.open_result = lambda *a, **k: None
    _sync_async(p)
    p._run_action()

    labels = _page_labels(out)
    cropped = [labels[i] for i, pg in enumerate(PdfReader(out).pages)
               if abs(float(pg.mediabox.width) / MM - 148) <= 1]
    assert cropped == ["P6"], \
        f"cropped {cropped}, but the selected page was P6 (labels: {labels})"
    return "the selected page is the one that changes"


def test_the_preview_still_draws_when_the_view_is_shorter_than_the_file():
    """The same mixed-up numbering reached the preview, which asked the
    flattened document for a page number that only existed in the original —
    so the pane went blank at exactly the moment the run was about to do
    nothing, and neither said why."""
    from tools.app_state import AppState
    src = _numbered_pdf("preview_src.pdf", 8)
    _open(src)
    model = AppState.get().page_model
    model.selected = {model.order[i] for i in range(5)}
    model.delete_selected()
    model.selected = {model.order[-1]}         # the last page still showing

    p = CropResizePanel(); p.log.log = lambda *a, **k: None
    pm, info = p._render_preview(500, 650, 1.0)
    assert pm is not None, f"the preview drew nothing: {info!r}"
    return "the preview draws against the document that is on screen"


def test_growing_a_cropped_page_does_not_restore_what_was_hidden():
    """Acrobat's crop hides the rest of the page; it does not delete it.
    Putting that page on a larger sheet used to scale and pad the hidden
    original, so the format landed on the uncropped file."""
    import pikepdf
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4

    W, H = A4
    src = os.path.join(_TMP, "hidden_crop.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    c.setFillColorRGB(1, 0, 0); c.rect(0, 0, W, H, fill=1, stroke=0)
    x0, y0, x1, y1 = 180.0, 250.0, 420.0, 560.0
    c.setFillColorRGB(1, 0, 1)
    c.rect(x0, y0, x1 - x0, y1 - y0, fill=1, stroke=0)
    c.showPage(); c.save()
    with pikepdf.open(src, allow_overwriting_input=True) as pdf:
        pdf.pages[0].CropBox = [x0, y0, x1, y1]
        pdf.save(src)

    def corners_and_center(path):
        doc = pdfium.PdfDocument(path)
        img = doc[0].render(scale=1).to_pil().convert("RGB")
        doc.close()
        w, h = img.size
        pts = (img.getpixel((2, 2)), img.getpixel((w - 3, 2)),
               img.getpixel((2, h - 3)), img.getpixel((w - 3, h - 3)),
               img.getpixel((w // 2, h // 2)))
        return pts

    def is_white(rgb):
        return min(rgb) > 230

    def is_magenta(rgb):
        r, g, b = rgb
        return r > 200 and b > 200 and g < 40

    from tools.i18n import tr
    _open(src)
    p = CropResizePanel(); p.apply_all.setChecked(True)
    p.log.log = lambda *a, **k: None
    p._media_format.set_format("A5  (148x210mm)")
    p._crop_format.set_format(tr("Wie Blattgröße"))
    p._crop_scale.setCurrentIndex(p._crop_scale.findData("fit"))
    out = os.path.join(_TMP, "hidden_crop_out.pdf")
    p.save_pdf = lambda *a, **k: out
    p.open_result = lambda *a, **k: None
    _sync_async(p)
    p._run_action()

    tl, tr, bl, br, mid = corners_and_center(out)
    assert is_magenta(mid), f"the cropped page itself is gone, center is {mid}"
    for name, rgb in (("tl", tl), ("tr", tr), ("bl", bl), ("br", br)):
        assert is_white(rgb), f"{name} is {rgb}, the hidden page came back"

    # A crop that already starts at the origin does not need a move, only a
    # bigger page. Extending the right edge used to skip the clip entirely,
    # and the hidden strip came back on that side alone.
    src2 = os.path.join(_TMP, "hidden_origin.pdf")
    c = canvas.Canvas(src2, pagesize=A4)
    c.setFillColorRGB(1, 0, 0); c.rect(0, 0, W, H, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 1); c.rect(0, 0, 300, 400, fill=1, stroke=0)
    c.showPage(); c.save()
    with pikepdf.open(src2, allow_overwriting_input=True) as pdf:
        pdf.pages[0].CropBox = [0, 0, 300, 400]
        pdf.save(src2)
    _open(src2)
    p = CropResizePanel(); p.apply_all.setChecked(True)
    p.log.log = lambda *a, **k: None
    p._media_format.set_format("Benutzerdefiniert (mm)")
    p._media_format.set_custom_size(200, 200)
    out2 = os.path.join(_TMP, "hidden_origin_out.pdf")
    p.save_pdf = lambda *a, **k: out2
    p.open_result = lambda *a, **k: None
    _sync_async(p)
    p._run_action()
    doc = pdfium.PdfDocument(out2)
    img = doc[0].render(scale=1).to_pil().convert("RGB")
    doc.close()
    right = img.getpixel((img.size[0] - 3, img.size[1] // 2))
    mid = img.getpixel((img.size[0] // 2, img.size[1] // 2))
    assert mid[2] > 200 and mid[0] < 40, f"the visible page was lost, center is {mid}"
    assert min(right) > 230, f"the hidden page came back on the larger sheet, right is {right}"
