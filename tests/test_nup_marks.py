"""N-Up trim marks follow placed page edges, not unused cell padding."""
import os
from dataclasses import replace
from unittest.mock import patch

import pikepdf
from reportlab.pdfgen import canvas

from tests.support import _TMP, _app, _nup_panel, _open, _sync_async, _wait_for
from tools.jobs import null_progress, submit
from tools.panels.nup import NUpLayout, _build_nup
from tools.panels._cropmarks import _crop_mark_segments, _trim_mark_segments
from tools.render.images import _render_image
from tools.render.region import cached_page_size_pt, page_size_pt
from tools.i18n import tr
from tools.panels._shared import MM_TO_PT


def _source(name):
    path = os.path.join(_TMP, name)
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
    source = _source("nup-mark-alignment.pdf")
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
            panel.nup_use_preparation.setChecked(False)
            panel.cols.setValue(2); panel.rows.setValue(2)
            panel.crop_marks.setChecked(True)
            panel.full_scale.setChecked(bool(fixed))
            settings = panel._nup_settings()
            # Use integral point values to check exact alignment at both zooms.
            panel._nup_settings = lambda: replace(
                settings, stock_size=(600, height),
                margins=(30, 50, 40, 60), gaps=(20, 40))
            panel._grid_image = lambda source, *_: images[source[1]]
            shown = []
            def marks(trim, *args, **kwargs):
                shown.append(trim)
                return _trim_mark_segments(trim, *args, **kwargs)
            with patch('tools.panels.nup._trim_mark_segments', side_effect=marks):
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
    source = _source("nup-mark-metadata.pdf")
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
            # Sizes may be cached before the same job has returned its boxes.
            panel._render_preview(600, 500, 1.0, async_load=True)
            assert _wait_for(lambda: panel._preview_meta_key is None)
            panel._render_preview(600, 500, 1.0, async_load=True)
            assert submitted.call_count == 1
    finally:
        panel.close(); panel.deleteLater(); _app.processEvents()


def test_nup_combines_independent_piece_and_stock_formats_with_marks():
    source = _source("nup-mark-combined.pdf")
    state = _open(source)
    state.page_model.order.reverse()
    state.page_model.selected = {0, 2}
    panel = _nup_panel()
    try:
        panel.rows.setValue(1)
        assert [edge.value() for edge in panel._nup_edges.fields] == [3] * 4
        assert (panel.gap_h.value(), panel.gap_v.value()) == (6, 6)
        assert not panel._press_marks.isChecked()
        custom = tr("Benutzerdefiniert (mm)")
        for selector, size in ((panel._media_format, (80, 60)),
                               (panel._crop_format, (72, 54)),
                               (panel.out_fmt, (200, 150))):
            selector.set_format(custom)
            selector.set_custom_size(*size)
        for field, value in zip(panel._trim_size, (66, 48)):
            field.setValue(value)
        assert panel._trim_format.is_custom()
        panel.nup_sheet_marks.setChecked(True)
        panel.crop_marks.setChecked(True)
        panel._crop_scale.setCurrentIndex(panel._crop_scale.findData("cut"))
        panel.full_scale.setChecked(True)
        panel._grid_image = lambda *_: None
        panel._page_view.setChecked(True)
        page_preview, _ = panel._render_preview(800, 600, 1)
        assert page_preview is not None
        assert panel._page_bar.property("page_total") == 2
        assert panel.media.size_label.text() == "80 × 60 mm"
        assert panel.trim.size_label.text() == "66 × 48 mm"
        panel._sheet_view.setChecked(True)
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
                                  (page.BleedBox, (3, 3, 197, 147)),
                                  (page.TrimBox, (3, 3, 197, 147))):
                assert all(abs(float(a) / MM_TO_PT - b) < .001 for a, b in zip(box, expected))
            ops = pikepdf.parse_content_stream(page)
            assert sum(str(op) == "Do" for _, op in ops) == 2
            segments = [(tuple(float(v) / MM_TO_PT for v in start),
                         tuple(float(v) / MM_TO_PT for v in end))
                        for (start, move), (end, line) in zip(ops, ops[1:])
                        if str(move) == "m" and str(line) == "l"]
            assert len(segments) == 48, "expected sheet and piece marks with cutting guides"
            # First piece is centred at (50, 75). Its bottom-left trim
            # corner is (17, 51) and its bleed starts at x=14.
            assert any(abs(y - 51) < .005 and abs(y2 - 51) < .005
                       and abs(x - (14 - 2 / MM_TO_PT)) < .005 and x2 < x
                       for (x, y), (x2, y2) in segments)
            assert sum(str(op) == "W" for _, op in ops) == 2, "pieces must clip to their cells"
        image = _render_image(out, 0, 800)
        assert image.pixelColor(220, 300).name() == "#0000ff"
        assert image.pixelColor(580, 300).name() == "#ff0000"
        assert image.pixelColor(400, 300).name() == "#ffffff", "artwork crossed the gutter"
        # Automatic stock is based on the prepared size, even before any
        # artwork is ready. Here it is 2×80 mm + 6 mm gap + 6 mm margins.
        panel.out_fmt.reset()
        panel.nup_sheet_marks.setChecked(False)
        auto_preview, _ = panel._render_preview(860, 330, 1)
        assert abs(auto_preview.width() - 860) <= 1 and abs(auto_preview.height() - 330) <= 1
        panel._run_action()
        with pikepdf.open(out) as pdf:
            assert abs(float(pdf.pages[0].mediabox[2]) / MM_TO_PT - 172) < .001
            assert abs(float(pdf.pages[0].mediabox[3]) / MM_TO_PT - 66) < .001
        panel.out_fmt.set_format(custom)
        panel.nup_sheet_marks.setChecked(True)
        # Bypass must use the original page dimensions and ignore even an
        # invalid preparation configuration.
        panel._media_format.set_custom_size(70, 50)
        assert panel._render_preview(800, 600, 1)[0] is None
        panel.nup_use_preparation.setChecked(False)
        assert panel._render_preview(800, 600, 1)[0] is not None
        panel._run_action()
        with pikepdf.open(out) as pdf:
            ops = pikepdf.parse_content_stream(pdf.pages[0])
            clips = [tuple(float(v) for v in rect) for (rect, op), (_, next_op)
                     in zip(ops, ops[1:]) if str(op) == "re" and str(next_op) == "W"]
            assert [clip[2:] for clip in clips] == [(120, 120), (200, 100)]
    finally:
        panel.close(); panel.deleteLater(); _app.processEvents()


def test_nup_uses_the_trimbox_pattern_for_both_mark_toggles():
    source = _source("nup-shared-pattern.pdf")
    _open(source)
    panel = _nup_panel()
    try:
        panel.rows.setValue(1)
        panel.src_combo.setCurrentIndex(1)
        panel.trim.button.click()
        panel.nup_use_preparation.setChecked(False)
        out = os.path.join(_TMP, "nup-shared-pattern-output.pdf")
        _sync_async(panel)
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        assert not panel._press_marks.isChecked()
        for pattern, piece_count, sheet_count in (("outline", 8, 4), ("registration", 32, 16)):
            panel._mark_pattern.setCurrentIndex(panel._mark_pattern.findData(pattern))
            for piece, sheet, count in ((True, False, piece_count), (False, True, sheet_count)):
                panel.crop_marks.setChecked(piece)
                panel.nup_sheet_marks.setChecked(sheet)
                with patch("tools.panels.nup._trim_mark_segments",
                           wraps=_trim_mark_segments) as preview_marks:
                    preview, _ = panel._render_preview(600, 500, 1)
                assert preview is not None
                assert preview_marks.call_count == (2 if piece else 1)
                assert all(call.args[3] == pattern for call in preview_marks.call_args_list)
                panel._run_action()
                with pikepdf.open(out) as pdf:
                    ops = pikepdf.parse_content_stream(pdf.pages[0])
                    assert sum(str(op) == "l" for _, op in ops) == count
        panel.gap_h.setValue(9)
        panel._nup_edges.fields[0].setValue(12)
        panel._reset_values()
        assert (panel.gap_h.value(), panel.gap_v.value()) == (6, 6)
        assert [edge.value() for edge in panel._nup_edges.fields] == [3] * 4
        assert panel._mark_pattern.currentData() == "guides"
    finally:
        panel.close(); panel.deleteLater(); _app.processEvents()


def test_nup_shortens_corner_marks_before_the_next_piece():
    source = os.path.join(_TMP, "nup-narrow-mark-gutter.pdf")
    with pikepdf.new() as pdf:
        pdf.add_blank_page(page_size=(200, 100))
        pdf.save(source)
    _open(source)
    panel = _nup_panel()
    try:
        panel.rows.setValue(1)
        panel.src_combo.setCurrentIndex(1)
        panel.gap_h.setValue(2.5)
        panel.crop_marks.setChecked(True)
        panel.full_scale.setChecked(True)
        preview_marks = []
        original_marks = NUpLayout.marks

        def capture(layout, pieces):
            marks = original_marks(layout, pieces)
            preview_marks.extend(marks)
            return marks

        with patch.object(NUpLayout, "marks", capture):
            preview, _ = panel._render_preview(600, 500, 1)
        assert preview is not None
        out = os.path.join(_TMP, "nup-narrow-mark-gutter-output.pdf")
        _sync_async(panel)
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        panel._run_action()
        with pikepdf.open(out) as pdf:
            ops = pikepdf.parse_content_stream(pdf.pages[0])
            marks = [tuple(float(v) for v in (*move, *line))
                     for (move, m), (line, l) in zip(ops, ops[1:])
                     if str(m) == "m" and str(l) == "l"]
        left, right = 3 * MM_TO_PT + 200, 5.5 * MM_TO_PT + 200
        gutter_ticks = [(x0, x1) for x0, y0, x1, y1 in marks
                        if left < x0 < right and y0 == y1 and x0 != x1]
        assert len(marks) == 32
        assert len(preview_marks) == len(marks)
        assert all(abs(a - b) <= .006 for actual, expected in zip(marks, preview_marks)
                   for a, b in zip(actual, expected))
        assert len(gutter_ticks) == 4
        assert all(left + .25 < min(tick) < max(tick) < right - .25
                   for tick in gutter_ticks)
    finally:
        panel.close(); panel.deleteLater(); _app.processEvents()


def test_registration_cross_is_omitted_as_a_whole_when_one_arm_is_obstructed():
    piece = (10, 10, 110, 110)
    stock = (0, 0, 200, 200)
    # This neighbour intersects the vertical arm of the left cross but not
    # its horizontal arm. A lone arm would no longer be a registration cross.
    neighbour = (7, 61, 8, 62)
    marks = _trim_mark_segments(piece, piece, stock, 'registration',
                                strict=False, obstacles=(neighbour,))
    assert len(marks) == 14
    assert not any(min(x0, x1) < 7.5 < max(x0, x1) and y0 == y1 == 60
                   for x0, y0, x1, y1 in marks)
