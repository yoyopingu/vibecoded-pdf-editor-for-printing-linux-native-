"""Compare composed preview pixels with the vector sheets that will print."""
import os
import pypdfium2 as pdfium
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QPainter, QPixmap
from tests.support import _TMP, _app, _wait_for
from tools.jobs import cancel_owner
from tools.render.document_cache import PDFIUM_LOCK
from tools.printing.preview import _PrintPreview
from tools.printing.handling import (
    build_nup_pdf, build_booklet_pdf, build_poster_pdf, poster_sheet_sizes)
from tools.pagebox import displayed_size, MM_TO_PT
from tools.printing.spool import FIT, _place_on_sheet, write_subset_pdf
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


def _compare(pv, output, clip=None):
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
            pv._draw_handling(painter, QRectF(0, 0, w, h), clip)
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


def test_preview_matches_printed_sheets_for_all_imposition_modes():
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
            ('nup', list(range(8)), {'count': 6, 'order': 'v', 'nup_rotate': True,
                                     'border': True}),
            ('nup', list(reversed(range(8))), {'count': 6, 'order': 'vr', 'nup_rotate': False}),
            ('booklet', list(range(5)), {'side': 'both', 'booklet_rotate': True}),
            ('booklet', list(range(8)), {'side': 'back', 'bind': 'right',
                                       'sheet_from': 2, 'sheet_to': 2, 'booklet_rotate': False}),
            ('poster', [0, 1], {'tile_pct': 137, 'overlap_mm': 0}),
            ('poster', [0, 1], {'tile_pct': 200, 'overlap_mm': 10}),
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
            elif mode == 'booklet':
                build_booklet_pdf(subset, None, paper, opts.get('bind', 'left'),
                                  opts.get('side', 'both'), opts.get('sheet_from', 1),
                                  opts.get('sheet_to', 0), opts['booklet_rotate'], out)
            else:
                build_poster_pdf(subset, None, paper, opts['tile_pct'],
                                 opts['overlap_mm'], False, False, out)
            _compare(pv, out)
            assert len(pv._images) <= 16

        pages = [0, 1]
        opts = {'tile_pct': 137, 'overlap_mm': 0}
        subset = os.path.join(_TMP, 'imposition_subset.pdf')
        write_subset_pdf(src, model, pages, subset)
        with PdfReader(subset) as reader:
            sizes = [displayed_size(page) for page in reader.pages]
        for physical in (False, True):
            pv.set_pages(pages)
            pv.update_settings(0, 'Custom.200x300', 0, 0, handling='poster',
                               handling_opts=opts, physical=physical)
            pv._current = 0
            pv._render_page()
            page_paper = poster_sheet_sizes(
                paper, 0, sizes, physical=physical,
                tile_pct=opts['tile_pct'], overlap_mm=opts['overlap_mm'])
            out = os.path.join(_TMP, f'imposition_poster_auto_{physical}.pdf')
            build_poster_pdf(subset, None, paper, opts['tile_pct'],
                             opts['overlap_mm'], False, False, out,
                             page_paper_pts=page_paper)
            _compare(pv, out)

        pages = [0]
        opts = {'tile_pct': 200, 'overlap_mm': 0}
        margin = 8.0
        write_subset_pdf(src, model, pages, subset)
        pv.set_pages(pages)
        pv.update_settings(0, 'Custom.200x300', 1, margin / MM_TO_PT,
                           handling='poster', handling_opts=opts, physical=True)
        pv._current = 0
        pv._render_page()
        tiled = os.path.join(_TMP, 'imposition_poster_margin_tiled.pdf')
        fitted = os.path.join(_TMP, 'imposition_poster_margin_fitted.pdf')
        build_poster_pdf(subset, None, paper, opts['tile_pct'],
                         opts['overlap_mm'], False, False, tiled)
        _place_on_sheet(tiled, fitted, paper[0], paper[1], FIT, 100,
                        physical=False, margin_pt=margin)
        clip = QRectF(margin, margin, paper[0] - 2 * margin,
                      paper[1] - 2 * margin)
        _compare(pv, fitted, clip)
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
            pv._set_caption(True, False, 100, 100, 10, 10)
            caption = pv._info_lbl.text()
            assert "9 mm" in caption, caption
            assert "50 mm" not in caption, caption
            pv.update_settings(0, "Custom.10x10mm", 1, 1, handling="poster",
                               handling_opts={"tile_pct": 100, "overlap_mm": 50},
                               physical=True)
            pv._set_caption(True, False, 100, 100, 10, 10)
            caption = pv._info_lbl.text()
            assert "7.2 mm" in caption, caption
            assert "9 mm" not in caption, caption
        finally:
            pv.close()
            pv.deleteLater()
            _app.processEvents()
