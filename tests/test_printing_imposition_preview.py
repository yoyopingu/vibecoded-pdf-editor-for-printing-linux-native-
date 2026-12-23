"""Compare composed preview pixels with the vector sheets that will print."""
import os
import pypdfium2 as pdfium
from reportlab.pdfgen import canvas
from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QColor, QPainter, QPixmap
from tests.support import _TMP, _app, _wait_for
from tools.jobs import cancel_owner
from tools.render.document_cache import PDFIUM_LOCK
from tools.printing.preview import _PrintPreview
from tools.printing.handling import (
    build_nup_pdf, build_booklet_pdf, build_poster_pdf)
from tools.printing.spool import write_subset_pdf
from tools.theme import _TV
from tools.viewer.model import PageModel


def _source():
    path = os.path.join(_TMP, 'imposition_colours.pdf')
    c = canvas.Canvas(path)
    for i, colour in enumerate(((1, 0, 0), (0, 1, 0), (0, 0, 1),
                                (1, 0, 1), (0, 1, 1), (1, .5, 0),
                                (.4, .4, .4), (.5, 0, .5))):
        w, h = (180, 260) if i % 2 == 0 else (260, 180)
        c.setPageSize((w, h))
        c.setFillColorRGB(*colour)
        c.rect(0, 0, w, h, stroke=0, fill=1)
        c.setFillColorRGB(0, 0, 0)
        c.rect(0, h * .7, w * .3, h * .3, stroke=0, fill=1)
        c.showPage()
    c.save()
    return path


def _compare(pv, output):
    layouts = pv._sheets()
    with PDFIUM_LOCK:
        with pdfium.PdfDocument(output) as doc:
            assert len(doc) == pv._nav_count()
    for i, layout in enumerate(layouts):
        if i:
            pv._next_page()
        visible = {pv._pages[slot.page] for slot in layout.slots}
        assert _wait_for(lambda: visible <= pv._images.keys()), 'sources never rendered'
        w, h = layout.size
        pm = QPixmap(round(w), round(h))
        pm.fill()
        painter = QPainter(pm)
        try:
            pv._draw_handling(painter, QRectF(0, 0, w, h))
        finally:
            painter.end()
        preview = pm.toImage()
        with PDFIUM_LOCK:
            with pdfium.PdfDocument(output) as doc:
                page = doc[i]
                try:
                    bm = page.render(scale=1)
                    actual = bm.to_pil().convert('RGB')
                    bm.close()
                finally:
                    page.close()
        for fx in (.07, .19, .37, .53, .71, .89):
            for fy in (.03, .09, .23, .41, .59, .77, .93, .97):
                x, y = int(w * fx), int(h * fy)
                a = preview.pixelColor(x, y)
                got, want = (a.red(), a.green(), a.blue()), actual.getpixel((x, y))
                assert max(abs(a - b) for a, b in zip(got, want)) < 20, (
                    pv._handling, i, (x, y), got, want)


def test_nup_and_booklet_previews_match_printed_sheets():
    src = _source()
    model = PageModel(8)
    model.move(0, 8)
    model.selected = {model.order[1]}
    model.rotate_selected(90)
    pv = _PrintPreview(src, model)
    pv.show()
    try:
        assert _wait_for(lambda: len(pv._sizes) == 8)
        paper = (200, 300)
        scenarios = [
            ('nup', [3, 5], {'count': 2, 'order': 'h', 'nup_rotate': True,
                             'border': True}),
            ('nup', list(range(8)), {'count': 6, 'order': 'v', 'nup_rotate': True,
                                     'border': True}),
            ('nup', list(reversed(range(8))), {'count': 6, 'order': 'vr', 'nup_rotate': False}),
            ('booklet', list(range(5)), {'side': 'both', 'booklet_rotate': True}),
            ('booklet', list(range(8)), {'side': 'back', 'bind': 'right',
                                       'sheet_from': 2, 'sheet_to': 2, 'booklet_rotate': False}),
        ]
        for mode, pages, opts in scenarios:
            pv.set_pages(pages)
            pv.update_settings(0, 'Custom.200x300', 1, 0, handling=mode, handling_opts=opts)
            pv._current = 0
            pv._render_page()
            subset = os.path.join(_TMP, 'imposition_subset.pdf')
            write_subset_pdf(src, model, pages, subset)
            out = os.path.join(_TMP, 'imposition_' + mode + '.pdf')
            if mode == 'nup':
                build_nup_pdf(subset, None, paper, opts['count'], opts['order'],
                              opts.get('border', False), opts['nup_rotate'], out)
            else:
                build_booklet_pdf(subset, None, paper, opts.get('bind', 'left'),
                                  opts.get('side', 'both'), opts.get('sheet_from', 1),
                                  opts.get('sheet_to', 0), opts['booklet_rotate'], out)
            _compare(pv, out)
            assert len(pv._images) <= 16

    finally:
        cancel_owner(pv)
        pv.close()
        pv.deleteLater()
        _app.processEvents()


def test_poster_overview_shows_opposite_corners_and_matches_tile_count():
    src = _source()
    pv = _PrintPreview(src, PageModel(8))
    pv.show()
    try:
        pv.set_pages([0, 1])
        for overlap in (0, 3):
            opts = {"tile_pct": 200, "overlap_mm": overlap}
            pv.update_settings(0, "Custom.180x260", 1, 0,
                               handling="poster", handling_opts=opts)
            pv._current = 0
            pv._render_page()
            assert _wait_for(lambda: pv._pixmap is not None)
            assert pv._nav_count() == 2
            layout = pv._sheets()[0]
            assert layout.count == (9 if overlap else 4)
            out = os.path.join(_TMP, "overview_tiles.pdf")
            assert build_poster_pdf(src, [0], layout.paper, 200, overlap, False, False, out) == layout.count

            pv._redraw_poster(420, 420)
            preview = pv._canvas.pixmap().toImage()
            w, h = layout.size
            scale = min(406 / w, 406 / h)
            x, y = (420 - w * scale) / 2, (420 - h * scale) / 2
            aw, ah = layout.artwork
            inset_x, inset_y = layout.artwork_offset
            dpr = preview.devicePixelRatio()

            def pixel(px, py):
                return preview.pixelColor(round(px * dpr), round(py * dpr))

            top_left = pixel(x + (inset_x + .1 * aw) * scale,
                             y + (inset_y + .1 * ah) * scale)
            bottom_right = pixel(x + (inset_x + .9 * aw) * scale,
                                 y + (inset_y + .9 * ah) * scale)
            assert top_left == QColor("black")
            assert bottom_right == QColor("red")
            grid_x = x + layout.step[0] * scale
            assert any(pixel(grid_x + offset / dpr, y + 15) == QColor(_TV["acc"])
                       for offset in (-1, 0, 1))
            if overlap:
                # Leaves equal unused stock on all four sides.
                for dx in (inset_x / 2, w - inset_x / 2):
                    for dy in (inset_y / 2, h - inset_y / 2):
                        assert pixel(x + dx * scale, y + dy * scale) == QColor(230, 234, 241)
            pv._next_page()
            assert _wait_for(lambda: set(pv._images) == {1})
            assert pv._page_lbl.text().startswith("Seite 2")
    finally:
        cancel_owner(pv)
        pv.close()
        pv.deleteLater()
        _app.processEvents()


def test_imposed_preview_never_guesses_geometry_while_metadata_is_pending():
    from unittest import mock

    class HeldJob:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    src = _source()
    model = PageModel(8)
    with mock.patch("tools.printing.preview.submit", side_effect=lambda *a, **k: HeldJob()) as submit:
        pv = _PrintPreview(src, model)
        try:
            pv.update_settings(0, "A4", 0, 0, handling="nup",
                               handling_opts={"count": 4})
            assert pv._sheets() == []
            assert not pv.ready_for_print()
            assert "Seiteninformationen" in pv._info_lbl.text()

            assert submit.call_count == 1, "layout changes restarted geometry"
            submit.call_args.kwargs["on_done"](({}, {0: "source is missing"}))
            assert "Seite 1" in pv._info_lbl.text()
            assert "source is missing" in pv._info_lbl.text()
            assert not pv.ready_for_print()
        finally:
            pv.close()
            pv.deleteLater()
            _app.processEvents()


def test_poster_caption_reports_effective_clamped_overlap():
    from unittest import mock

    class HeldJob:
        cancelled = False

        def cancel(self):
            self.cancelled = True

    src = _source()
    model = PageModel(8)
    with mock.patch("tools.printing.preview.submit", side_effect=lambda *a, **k: HeldJob()) as submit:
        pv = _PrintPreview(src, model)
        try:
            pv.set_pages([0])
            submit.call_args.kwargs["on_done"](({0: (100, 100)}, {}))
            pv.update_settings(0, "Custom.10x10mm", 1, 0, handling="poster",
                               handling_opts={"tile_pct": 100, "overlap_mm": 50})
            caption = pv._info_lbl.text()
            assert "9 mm" in caption, caption
            assert "50 mm" not in caption, caption
            pv.update_settings(0, "Custom.10x10mm", 1, 1, handling="poster",
                               handling_opts={"tile_pct": 100, "overlap_mm": 50},
                               physical=True)
            caption = pv._info_lbl.text()
            assert "7.2 mm" in caption, caption
            assert "9 mm" not in caption, caption
        finally:
            pv.close()
            pv.deleteLater()
            _app.processEvents()



def test_preview_renders_more_source_pixels_when_the_canvas_grows():
    src = _source()
    pv = _PrintPreview(src, PageModel(8))
    pv.set_pages([0])
    pv.resize(316, 350)
    pv.show()

    def source_edge():
        if pv._pixmap is None:
            return 0
        return max(pv._pixmap.width(), pv._pixmap.height())

    try:
        assert _wait_for(lambda: source_edge() >= pv._source_targets()[0])
        small = source_edge()
        pv.resize(316, 710)
        assert _wait_for(lambda: source_edge() > small)
        assert 2 * pv._canvas.width() <= source_edge() <= 2049
        composed = pv._canvas.pixmap()
        dpr = pv._canvas.devicePixelRatioF()
        assert composed.devicePixelRatio() == dpr
        assert abs(composed.width() / dpr - pv._canvas.width()) <= 1

        # A blank booklet back has raster targets for zero source pages.
        pv.update_settings(0, "A4", 1, 0, handling="booklet")
        pv._next_page()
        assert pv._current == 1
        assert pv._source_targets() == {}
    finally:
        pv.cancel_pending()
        pv.close()
        pv.deleteLater()
        _app.processEvents()
