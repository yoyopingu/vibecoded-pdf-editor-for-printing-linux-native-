"""N-Up trim marks follow placed page edges, not unused cell padding."""
import os
from dataclasses import replace
from unittest.mock import patch

import pikepdf
from reportlab.pdfgen import canvas

from tests.support import _TMP, _app, _nup_panel, _open, _sync_async, _wait_for
from tools.jobs import null_progress, submit
from tools.panels.nup import _build_nup
from tools.panels._cropmarks import _crop_mark_segments
from tools.render.images import _render_image
from tools.render.region import cached_page_size_pt, page_size_pt
from tools.i18n import tr
from tools.panels._shared import MM_TO_PT


def _source():
    path = os.path.join(_TMP, 'mixed-nup-mark-source.pdf')
    c = canvas.Canvas(path)
    for size, colour in (((200, 100), (1, 0, 0)),
                         ((300, 300), (0, 1, 0)),
                         ((120, 120), (0, 0, 1))):
        c.setPageSize(size)
        c.setFillColorRGB(*colour)
        c.rect(0, 0, *size, fill=1, stroke=0)
        c.showPage()
    c.save()
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        # A nonzero CropBox plus /Rotate: visible page is 100 x 200 points.
        pdf.pages[1].CropBox = [50, 40, 250, 140]
        pdf.pages[1].Rotate = 90
        pdf.save(path)
    return path


def test_nup_trim_marks_match_real_page_edges_in_preview_and_pdf():
    source = _source()
    cases = ((None, 500, 190, [(40, 315, 280, 435),
                              (372.5, 280, 467.5, 470),
                              (65, 50, 255, 240)]),
             (1.0, 560, 220, [(60, 370, 260, 470),
                              (370, 320, 470, 520),
                              (100, 100, 220, 220)]))
    images = {i: _render_image(source, i, 400) for i in range(3)}
    for fixed, height, slot_height, expected in cases:
        # Asymmetric margins, two rows/columns, nonzero gutters, one blank slot.
        params = (600, height, 30, 50, 40, 60, 20, 40, 240, slot_height, 2, 2)
        out = os.path.join(_TMP, f'nup-marks-{height}.pdf')
        _build_nup(source, out, [0, 1, 2, None], params, 4, null_progress(),
                   crop_marks=True, fixed_scale=fixed)
        segments = []
        with pikepdf.open(out) as pdf:
            start = None
            for operands, operator in pikepdf.parse_content_stream(pdf.pages[0]):
                if str(operator) == 'm':
                    start = tuple(float(v) for v in operands)
                elif str(operator) == 'l':
                    segments.append(start + tuple(float(v) for v in operands))
        expected_segments = _crop_mark_segments(expected)
        assert len(segments) == len(expected_segments), 'blank cells must not get trim marks'
        for actual, wanted in zip(segments, expected_segments):
            assert all(abs(a - b) <= .006 for a, b in zip(actual, wanted)), (actual, wanted)

        _open(source)
        panel = _nup_panel()
        try:
            panel.cols.setValue(2); panel.rows.setValue(2)
            panel.crop_marks.setChecked(True)
            panel._crop_scale.setCurrentIndex(
                panel._crop_scale.findData("actual" if fixed else "fit"))
            panel._media_target = ("size", (600, height))
            panel._margins_mm = lambda: tuple(x / MM_TO_PT for x in (30, 50, 40, 60))
            settings = panel._nup_settings()
            # Use integral point values to check exact alignment at both zooms.
            panel._nup_settings = lambda: replace(settings, gaps=(20, 40))
            panel._grid_image = lambda source, *_: images[source[1]]
            shown = []
            def marks(rects):
                shown.extend(rects)
                return _crop_mark_segments(rects)
            with patch('tools.panels.nup._crop_mark_segments', side_effect=marks):
                preview, _ = panel._render_preview(1200, height * 2, 1.0)
            assert len(shown) == len(expected)
            for actual, wanted in zip(shown, expected):
                assert all(abs(a - b) < .001 for a, b in zip(actual, wanted)), (actual, wanted)
            preview = preview.toImage()
            _sync_async(panel)
            panel.save_pdf = lambda *_: out
            panel.open_result = lambda *_: None
            panel._run_action()
            exported = _render_image(out, 0, 1200)
            for rect, colour in zip(expected, ('#ff0000', '#00ff00', '#0000ff')):
                x0, y0, x1, y1 = rect
                for image in (preview, exported):
                    assert image.pixelColor(round(x0 + x1), round((height - (y0 + y1)/2)*2)).name() == colour
                    # The horizontal bottom-left crop tick must line up with
                    # the actual page edge, even when the cell has padding.
                    x, y = round((x0 - 5.5) * 2), round((height - y0) * 2)
                    assert image.pixelColor(x, y).lightness() < 150
        finally:
            panel.close(); panel.deleteLater(); _app.processEvents()


def test_nup_reads_visible_sheet_geometry_in_one_background_job():
    source = _source()
    _open(source)
    panel = _nup_panel()
    try:
        panel.cols.setValue(2); panel.rows.setValue(2)
        panel.crop_marks.setChecked(True)
        # Warm only the representative page, as on initial preview entry.
        page_size_pt(source, 0)
        panel._grid_image = lambda *a: None
        with patch('tools.panels.crop_resize.submit', wraps=submit) as submitted:
            panel._render_preview(600, 500, 1.0, async_load=True)
            assert _wait_for(lambda: all(cached_page_size_pt(source, i) for i in range(3)))
            assert cached_page_size_pt(source, 1) == (100, 200)
            panel._render_preview(600, 500, 1.0, async_load=True)
            assert submitted.call_count == 1
    finally:
        panel.close(); panel.deleteLater(); _app.processEvents()


def test_nup_combines_custom_stock_sheet_trim_and_piece_marks():
    source = _source()
    state = _open(source)
    state.page_model.order.reverse()
    state.page_model.selected = {0, 2}
    panel = _nup_panel()
    try:
        panel.rows.setValue(1)
        custom = tr("Benutzerdefiniert (mm)")
        for selector, size in ((panel._media_format, (200, 150)),
                               (panel._crop_format, (180, 130)),
                               (panel._trim_format, (170, 120))):
            selector.set_format(custom)
            selector.set_custom_size(*size)
        panel._press_marks.setChecked(True)
        panel.crop_marks.setChecked(True)
        panel._crop_scale.setCurrentIndex(panel._crop_scale.findData("cut"))
        panel._grid_image = lambda *_: None
        shown = []
        with patch("tools.panels.crop_resize.paint_page_number",
                   side_effect=lambda _p, _r, page: shown.append(page)):
            preview, _ = panel._render_preview(800, 600, 1)
        assert shown == [2, 0]
        assert abs(preview.width() - 800) <= 1 and abs(preview.height() - 600) <= 1
        assert panel._page_bar.property("page_total") == 1

        out = os.path.join(_TMP, "combined-nup-and-trim.pdf")
        _sync_async(panel)
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        panel._run_action()
        with pikepdf.open(out) as pdf:
            assert len(pdf.pages) == 1
            page = pdf.pages[0]
            for box, expected in ((page.CropBox, (0, 0, 200, 150)),
                                  (page.BleedBox, (10, 10, 190, 140)),
                                  (page.TrimBox, (15, 15, 185, 135))):
                assert all(abs(float(a) / MM_TO_PT - b) < .001 for a, b in zip(box, expected))
            ops = pikepdf.parse_content_stream(page)
            assert sum(str(op) == "Do" for _, op in ops) == 2
            assert sum(str(op) == "l" for _, op in ops) > 8, "missing piece marks"
            assert sum(str(op) == "W" for _, op in ops) == 2, "pieces must clip to their cells"
        image = _render_image(out, 0, 800)
        assert image.pixelColor(220, 300).name() == "#0000ff"
        assert image.pixelColor(580, 300).name() == "#ff0000"
        assert image.pixelColor(400, 300).name() == "#ffffff", "artwork crossed the gutter"
    finally:
        panel.close(); panel.deleteLater(); _app.processEvents()
