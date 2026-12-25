"""
Tools Nup.
"""
import os, hashlib, time, math
from unittest.mock import patch
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from tools.jobs import null_progress
from tools.app_state import AppState
import pypdfium2 as pdfium
from tools.panels.impose import ImposePanel, _booklet_sides
from tools.panels.nup import _build_nup, _nup_sheet_count, _nup_sheet_pages
from tests.support import FX, MM, _BK_GREY, _TMP, _app, _ink_margins, _nup, _nup_panel, _open, _sync_async


def _booklet_halves(path):
    """Decode an imposed booklet: one (left, right) tuple per sheet, each entry
    the 1-based source page that landed there or "blank"."""
    d = pdfium.PdfDocument(path)
    out = []
    for pg in d:
        im = pg.render(scale=0.25).to_pil().convert("L")
        w, h = im.size
        row = []
        for k in (0, 1):
            half = im.crop((w * k // 2, 0, w * (k + 1) // 2, h))
            hw, hh = half.size
            patch = half.crop((int(hw*.3), int(hh*.3), int(hw*.7), int(hh*.7)))
            mean = sum(patch.get_flattened_data()) / (patch.size[0]*patch.size[1]) / 255.0
            if mean > 0.94:
                row.append("blank"); continue
            best = min(range(32), key=lambda j: abs(_BK_GREY(j) - mean))
            row.append(best + 1 if abs(_BK_GREY(best) - mean) < 0.008 else f"?{mean:.3f}")
        out.append(tuple(row))
    d.close()
    return out


def _impose(path, open_first=True, **kw):
    """Run the Broschüre tool on `path` and return the output file.

    `open_first=False` keeps the PageModel AppState already carries — the point
    of the page-manager test is that the tool follows that model."""
    if open_first:
        _open(path)
    p = ImposePanel(); _sync_async(p)
    for attr, val in kw.items():
        w = getattr(p, attr)
        (w.setCurrentIndex if hasattr(w, "setCurrentIndex") else w.setChecked)(val)
    o = os.path.join(_TMP, f"impose_{os.path.basename(path)}")
    p.save_pdf = lambda *a, **k: o
    cap = {}; p.open_result = lambda path_, t="": cap.update(p=path_)
    p._run_action()
    return cap["p"]


def test_nup_source_modes():
    _open(FX["normal"])      # 5 pages
    def sheets(mode):
        p = _nup_panel(); p.cols.setValue(2); p.rows.setValue(2); p.src_combo.setCurrentIndex(mode)
        out = os.path.join(_TMP, f"nup{mode}.pdf"); p.save_pdf = lambda *a, **k: out
        cap = {}; p.open_result = lambda path, t="": cap.update(p=path); _sync_async(p)
        p._run_action(); return len(PdfReader(cap["p"]).pages)
    assert sheets(0) == 2, "sequential 5p 2x2 should be 2 sheets"
    assert sheets(1) == 5, "repeat-each-page should be 5 sheets"
    assert sheets(2) == 2, "cut-and-stack 5p 2x2 should be 2 sheets"
    assert sheets(3) == 2, "duplex cut-and-stack 5p 2x2 should be 2 sides"


def test_nup_single_page_sequential_uses_one_slot():
    assert _nup_sheet_pages(1, 4, 0, 0) == [0, None, None, None]
    assert _nup_sheet_pages(1, 4, 1, 0) == [0, 0, 0, 0]
    _open(FX["single"])
    p = _nup_panel()
    try:
        p.cols.setValue(2); p.rows.setValue(2)
        p.src_combo.setCurrentIndex(0)
        out = os.path.join(_TMP, "single-sequential.pdf")
        p.save_pdf = lambda *a, **k: out
        p.open_result = lambda *a: None
        _sync_async(p)
        p._run_action()
        with PdfReader(out) as reader:
            assert len(reader.pages) == 1
            assert reader.pages[0].extract_text().split() == ["ONLY"]
        p._grid_image = lambda *a: None
        shown = []
        with patch("tools.panels.crop_resize.paint_page_number",
                   side_effect=lambda _p, _r, page: shown.append(page + 1)):
            p._render_preview(400, 400, 1.0)
        assert shown == [1]
        assert p._page_bar.property("page_total") == 1
    finally:
        p.close()
        p.deleteLater()
        _app.processEvents()


def test_nup_switches_source_modes_on_a_long_document():
    """A mode change must affect both the visible slots and the exported PDF."""
    source = os.path.join(_TMP, "long-nup-source.pdf")
    doc = canvas.Canvas(source, pagesize=(200, 200))
    for page in range(1, 514):
        doc.drawString(40, 80, str(page))
        doc.showPage()
    doc.save()
    _open(source)
    panel = _nup_panel()
    try:
        panel.cols.setValue(2)
        panel.rows.setValue(2)
        panel._grid_image = lambda *_: None
        out = os.path.join(_TMP, "long-nup-output.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda *_: None
        _sync_async(panel)
        shown = []
        with patch("tools.panels.crop_resize.paint_page_number",
                   side_effect=lambda _p, _r, page: shown.append(page + 1)):
            for mode, sheets, first, last in (
                (1, 513, [1, 1, 1, 1], [513, 513, 513, 513]),
                (0, 129, [1, 2, 3, 4], [513]),
                (2, 129, [1, 130, 259, 388], [129, 258, 387]),
            ):
                panel._page_bar.setValue(0)
                panel.src_combo.setCurrentIndex(mode)
                shown.clear()
                panel._render_preview(400, 400, 1.0)
                assert shown == first, (mode, shown)
                assert panel._page_bar.property("page_total") == sheets

                shown.clear()
                panel._page_bar.setValue(sheets - 1)
                panel._render_preview(400, 400, 1.0)
                assert shown == last, (mode, shown)

                panel._run_action()
                with PdfReader(out) as reader:
                    assert len(reader.pages) == sheets
                    for sheet, expected in ((0, first), (sheets - 1, last)):
                        assert reader.pages[sheet].extract_text().split() == [
                            str(page) for page in expected]
    finally:
        panel.close()
        panel.deleteLater()
        _app.processEvents()


def test_nup_cut_stack_pile_order():
    """Cutting each slot into a pile must recover every page exactly once."""
    for pages in (1, 2, 5, 19, 20, 21):
        for slots in (1, 2, 4, 6):
            sheets = [_nup_sheet_pages(pages, slots, 2, sheet)
                      for sheet in range(_nup_sheet_count(pages, slots, 2))]
            stacked = [sheet[slot] for slot in range(slots) for sheet in sheets
                       if sheet[slot] is not None]
            assert stacked == list(range(pages)), (pages, slots, sheets)
    assert _nup_sheet_pages(20, 2, 2, 0) == [0, 10]
    assert _nup_sheet_pages(20, 2, 2, 9) == [9, 19]
    assert _nup_sheet_pages(5, 4, 2, 1) == [1, 3, None, None]


def test_nup_duplex_cut_stack_pile_order():
    """Front/back pairs must recover source order after cutting duplex sheets."""
    for pages in (1, 2, 5, 19, 20, 21):
        for slots, cols in ((1, 1), (2, 2), (4, 2), (6, 3)):
            sides = [_nup_sheet_pages(pages, slots, 3, sheet, cols)
                     for sheet in range(_nup_sheet_count(pages, slots, 3))]
            assert len(sides) % 2 == 0
            piles = [[] for _ in range(slots)]
            for physical in range(len(sides) // 2):
                front, back = sides[2 * physical:2 * physical + 2]
                for slot in range(slots):
                    row, col = divmod(slot, cols)
                    back_slot = row * cols + cols - 1 - col
                    piles[slot].extend(page for page in (front[slot], back[back_slot])
                                       if page is not None)
            stacked = [page for pile in piles for page in pile]
            assert stacked == list(range(pages)), (pages, slots, cols, sides)

    assert _nup_sheet_pages(20, 2, 3, 0, 2) == [0, 10]
    assert _nup_sheet_pages(20, 2, 3, 1, 2) == [11, 1]
    assert _nup_sheet_pages(5, 4, 3, 0, 2) == [0, 2, 4, None]
    assert _nup_sheet_pages(5, 4, 3, 1, 2) == [3, 1, None, None]
    assert _nup_sheet_pages(1, 4, 3, 0, 2) == [0, None, None, None]
    assert _nup_sheet_pages(1, 4, 3, 1, 2) == [None, None, None, None]


def test_nup_cut_stack_export_and_preview():
    """Actual exported slots and preview placeholders use the same pile order."""
    for count in (20, 19, 1):
        source = os.path.join(_TMP, f"cut-stack-source-{count}.pdf")
        writer = PdfWriter()
        reader = PdfReader(FX["booklet32"])
        for page in reader.pages[:count]:
            writer.add_page(page)
        writer.write(source)
        _open(source)
        p = _nup_panel()
        try:
            p.cols.setValue(2); p.rows.setValue(1)
            p.src_combo.setCurrentIndex(2)
            out = os.path.join(_TMP, f"cut-stack-{count}.pdf")
            p.save_pdf = lambda *a, **k: out
            p.open_result = lambda *a: None
            _sync_async(p)
            p._run_action()
            actual = _booklet_halves(out)
            sheets = math.ceil(count / 2)
            expected = [(sheet + 1,
                         sheet + sheets + 1 if sheet + sheets < count else "blank")
                        for sheet in range(sheets)]
            assert actual == expected, (count, actual, expected)
            p._grid_image = lambda *a: None
            for sheet in range(sheets):
                p._sheet_index = sheet
                shown = []
                with patch("tools.panels.crop_resize.paint_page_number",
                           side_effect=lambda _p, _r, page: shown.append(page + 1)):
                    p._render_preview(400, 400, 1.0)
                assert shown == [page for page in expected[sheet] if page != "blank"]
                assert p._page_bar.property("page_total") == sheets
            AppState.get().current_page = count - 1
            assert p._sheet_index == (count - 1) % sheets
        finally:
            p.close()
            p.deleteLater()


def test_nup_duplex_cut_stack_export_and_preview():
    count = 8
    source = os.path.join(_TMP, "duplex-cut-stack-source.pdf")
    doc = canvas.Canvas(source, pagesize=(200, 200))
    for page in range(count):
        doc.drawString(40, 80, str(page + 1))
        doc.showPage()
    doc.save()
    _open(source)
    p = _nup_panel()
    try:
        p.cols.setValue(2); p.rows.setValue(1)
        p.src_combo.setCurrentIndex(3)
        out = os.path.join(_TMP, "duplex-cut-stack.pdf")
        p.save_pdf = lambda *a, **k: out
        p.open_result = lambda *a: None
        _sync_async(p)
        p._run_action()
        expected = [[1, 5], [6, 2], [3, 7], [8, 4]]
        with PdfReader(out) as reader:
            assert len(reader.pages) == len(expected)
            actual = [[int(value) for value in page.extract_text().split()]
                      for page in reader.pages]
        assert actual == expected

        p._grid_image = lambda *a: None
        for sheet, expected_pages in enumerate(expected):
            p._sheet_index = sheet
            shown = []
            with patch("tools.panels.crop_resize.paint_page_number",
                       side_effect=lambda _p, _r, page: shown.append(page + 1)):
                p._render_preview(400, 400, 1.0)
            assert shown == expected_pages
            assert p._page_bar.property("page_total") == len(expected)
            side = "Vorderseite" if sheet % 2 == 0 else "Rückseite"
            assert side in p._page_status.text()
        AppState.get().current_page = count - 1
        assert p._sheet_index == 3
    finally:
        p.close()
        p.deleteLater()
        _app.processEvents()


def test_nup_preview_differs_by_mode():
    _open(FX["normal"])
    nup = _nup_panel(); nup.cols.setValue(2); nup.rows.setValue(2)
    nup.resize(900, 600); nup.show(); _app.processEvents()
    def h(mode):
        nup.src_combo.setCurrentIndex(mode)
        for _ in range(600):
            nup._pane.refresh(); _app.processEvents()
            if "rendert" not in nup._preview_info.text(): break
            time.sleep(0.005)
        nup._pane.refresh(); _app.processEvents()
        pm = nup._preview.pixmap(); img = pm.toImage(); ptr = img.bits(); ptr.setsize(img.sizeInBytes())
        return hashlib.md5(bytes(ptr)).hexdigest()
    assert h(0) != h(1), "preview identical for both source modes"


def test_nup_preview_navigates_output_sheets():
    """The sheet track previews every sheet the export will produce."""
    _open(FX["normal"])  # five pages, hence two 2x2 sheets
    p = _nup_panel()
    p.cols.setValue(2); p.rows.setValue(2)
    shown = []
    p._grid_image = lambda source, *_: shown.append(source[1]) or None

    p._render_preview(400, 400, 1.0)
    assert p._page_bar.property("page_total") == 2 and p._page_bar.maximum() == 1
    assert set(shown) == {0, 1, 2, 3}
    shown.clear()
    p._page_bar.setValue(1)
    p._render_preview(400, 400, 1.0)
    assert shown == [4] and p._sheet_index == 1
    assert "2" in p._page_status.text()

    p.src_combo.setCurrentIndex(1)
    p._render_preview(400, 400, 1.0)
    assert p._page_bar.property("page_total") == 5 and p._page_bar.maximum() == 4
    shown.clear()
    p._page_bar.setValue(4)
    p._render_preview(400, 400, 1.0)
    assert shown == [4, 4, 4, 4]
    p._step_preview_page(-1)
    assert p._sheet_index == 3
    AppState.get().current_page = 2
    assert p._sheet_index == 2, "source selection should locate its repeat sheet"
    p.src_combo.setCurrentIndex(0)
    p._render_preview(400, 400, 1.0)
    AppState.get().current_page = 4
    assert p._sheet_index == 1, "source selection should locate its packed sheet"
    p.deleteLater()


def test_nup_crop_marks():
    _open(FX["normal"])
    A4w, A4h = A4; ml = mt = 14.0; gap = 8.5
    sw = (A4w-2*ml-gap)/2; sh = (A4h-2*mt-gap)/2
    params = (A4w, A4h, mt, mt, ml, ml, gap, gap, sw, sh, 2, 2)
    nomark = os.path.join(_TMP, "nm.pdf"); withm = os.path.join(_TMP, "wm.pdf")
    _build_nup(FX["normal"], nomark, [0, 1, 2, 3], params, 4, null_progress(), crop_marks=False)
    _build_nup(FX["normal"], withm, [0, 1, 2, 3], params, 4, null_progress(), crop_marks=True)
    def left_margin_dark(path):
        d = pdfium.PdfDocument(path); im = d[0].render(scale=2).to_pil().convert("L"); d.close()
        return min(im.crop((0, 0, int(ml*2), im.size[1])).get_flattened_data())
    assert left_margin_dark(nomark) > 200 and left_margin_dark(withm) < 80


def test_nup_centres_content():
    """The placed page must sit exactly in the middle of its slot — whatever
    boxes or /Rotate the source carries. A stale/inset CropBox or a rotation used
    to shift it by millimetres because the layout was measured on the MediaBox
    while qpdf placed the TrimBox."""
    for fx in ("framed", "framed_cropbox", "framed_rot90"):
        out, _ = _nup(FX[fx], margins=20.0, name=f"centre_{fx}.pdf")
        L, R, B, Tp = _ink_margins(out)
        assert abs(L-R) < 0.4 and abs(B-Tp) < 0.4, \
            f"{fx}: not centred — L={L:.2f} R={R:.2f} B={B:.2f} T={Tp:.2f} mm"
        assert min(L, R, B, Tp) >= 19.5, f"{fx}: content inside the 20 mm margin"


def test_nup_auto_format_keeps_margins():
    """"Wie Quellseite × Raster" must add the margins around the page instead of
    scaling the page down inside them — 10 mm requested is 10 mm on all four
    sides, not 10 mm at the sides and 14 mm top/bottom."""
    for fx in ("framed", "framed_rot90"):
        out, _ = _nup(FX[fx], fmt=None, margins=10.0, name=f"auto_{fx}.pdf")
        for m in _ink_margins(out):
            assert abs(m - 10.0) < 0.4, f"{fx}: margins {_ink_margins(out)} != 10 mm"
        d = pdfium.PdfDocument(FX[fx]); sw, sh = d[0].get_width(), d[0].get_height(); d.close()
        d = pdfium.PdfDocument(out);    ow, oh = d[0].get_width(), d[0].get_height(); d.close()
        assert abs(ow - (sw + 20*MM)) < 1 and abs(oh - (sh + 20*MM)) < 1, \
            f"{fx}: sheet {ow:.0f}x{oh:.0f} should be the page plus 2x10 mm"


def test_nup_rejects_impossible_margins():
    """Margins wider than the sheet must be reported, not silently squeezed into
    a 1 pt slot in the corner."""
    _open(FX["framed"])
    p = _nup_panel()
    p.out_fmt.set_format("A4  (210x297mm)")
    p._nup_edges.fields[0].setValue(120.0); p._nup_edges.fields[2].setValue(120.0)
    p.save_pdf = lambda *a, **k: os.path.join(_TMP, "never.pdf")
    _sync_async(p)
    try:
        p._run_action()
        raise AssertionError("no error for margins wider than the sheet")
    except ValueError:
        pass
    pm, info = p._render_preview(400, 400, 1.0)
    assert pm is None and "Platz" in info, f"preview should explain the problem, got {info!r}"


def test_booklet_pads_to_multiples_of_four():
    """A folded sheet carries four pages, so the imposition always rounds up to a
    multiple of four — and it must do that by adding blank *slots* at the end,
    never by dropping or duplicating a source page."""
    for n in (1, 2, 3, 4, 5, 6, 29, 30, 31, 32):
        sides = _booklet_sides(n)
        flat  = [i for side in sides for i in side]
        assert sorted(i for i in flat if i is not None) == list(range(n)), \
            f"n={n}: pages lost or duplicated — {flat}"
        assert len(flat) % 4 == 0 and 0 <= len(flat) - n < 4, \
            f"n={n}: padded to {len(flat)} slots"
    # 4 pages fold as [back|front] then [inside-left|inside-right]
    assert _booklet_sides(4) == [[3, 0], [1, 2]]


def test_booklet_page_order():
    """32 pages must come out in saddle-stitch order with nothing blank: the back
    cover (page 32) shares the first sheet with the front cover, and page 2 lands
    on the reverse of it."""
    out = _impose(FX["booklet32"])
    got = _booklet_halves(out)
    want = [(32, 1), (2, 31), (30, 3), (4, 29), (28, 5), (6, 27), (26, 7), (8, 25),
            (24, 9), (10, 23), (22, 11), (12, 21), (20, 13), (14, 19), (18, 15), (16, 17)]
    assert got == want, f"booklet order wrong:\n got {got}\nwant {want}"


def test_booklet_keeps_rotation_and_visible_box():
    """The imposition must place pages the way the viewer shows them. Measuring
    the raw MediaBox with pypdf's merge_transformed_page dropped /Rotate and let
    a print PDF's bleed decide the sheet size."""
    import pikepdf
    src = os.path.join(_TMP, "booklet32_boxes.pdf")
    with pikepdf.open(FX["booklet32"]) as pdf:
        pdf.pages[16].obj["/Rotate"] = 180              # upside down in the viewer
        for i in (0, 31):                               # 3 mm bleed around the trim
            pdf.pages[i].obj["/MediaBox"] = pikepdf.Array([-8.5, -8.5, 603.78, 850.39])
            pdf.pages[i].obj["/CropBox"]  = pikepdf.Array([0, 0, 595.28, 841.89])
        pdf.save(src)
    out = _impose(src)

    d = pdfium.PdfDocument(out)
    w, h = d[0].get_width(), d[0].get_height()
    assert abs(w - 2*595.28) < 1 and abs(h - 841.89) < 1, \
        f"bleed inflated the sheet to {w:.0f}x{h:.0f}, expected A3 landscape"
    # page 17 sits on the right of the last sheet; turned 180° its black bar is
    # at the top, not the bottom.
    im = d[15].render(scale=0.25).to_pil().convert("L"); d.close()
    iw, ih = im.size
    half = im.crop((iw // 2, 0, iw, ih)); hw, hh = half.size
    def _mean(box):
        c = half.crop(box)
        return sum(c.get_flattened_data()) / (c.size[0] * c.size[1]) / 255.0
    assert _mean((0, 0, hw, int(hh*.07))) < _mean((0, int(hh*.93), hw, hh)), \
        "the /Rotate of the source page was dropped"
    assert _booklet_halves(out)[0] == (32, 1), "bleed/rotation changed the page order"


def test_booklet_annotation_content_survives():
    """Content that lives in an annotation appearance (a stamp, a filled form
    field) is on the page for the user, so it must be on the printed sheet too —
    a page turned into a Form XObject leaves its annotations behind."""
    import pikepdf
    src = os.path.join(_TMP, "booklet32_stamp.pdf")
    with pikepdf.open(FX["booklet32"]) as pdf:
        ap = pikepdf.Stream(pdf, b"0 0 0 rg 0 0 300 300 re f")
        ap.Type = pikepdf.Name.XObject; ap.Subtype = pikepdf.Name.Form
        ap.BBox = pikepdf.Array([0, 0, 300, 300])
        pdf.pages[31].obj["/Annots"] = pikepdf.Array([pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Stamp,
                               Rect=pikepdf.Array([150, 250, 450, 550]), F=4,
                               AP=pikepdf.Dictionary(N=ap)))])
        pdf.save(src)
    out = _impose(src)
    d = pdfium.PdfDocument(out)
    im = d[0].render(scale=0.25).to_pil().convert("L"); d.close()
    w, h = im.size
    left = im.crop((0, 0, w // 2, h))
    px = list(left.get_flattened_data())
    black = sum(1 for v in px if v < 60) / len(px)
    assert black > 0.15, \
        f"the stamp on page 32 is missing from the sheet (black {black:.3f})"


def test_imposition_refuses_unflattened_visible_annotations():
    import pikepdf
    from tools.panels._imposition import _build_impose

    src = os.path.join(_TMP, "imposition_unflattened_stamp.pdf")
    out = os.path.join(_TMP, "imposition_unflattened_output.pdf")
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(300, 300))
        appearance = pdf.make_stream(b"0 0 0 rg 0 0 50 50 re f")
        appearance.Type = pikepdf.Name.XObject
        appearance.Subtype = pikepdf.Name.Form
        appearance.BBox = pikepdf.Array([0, 0, 50, 50])
        page.obj.Annots = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Stamp,
            Rect=[10, 10, 60, 60], AP=pikepdf.Dictionary(N=appearance)))])
        pdf.save(src)
    params = (600, 300, 0, 0, 0, 0, 0, 0, 300, 300, 2, 1)
    actions = (
        lambda: _build_impose(src, out, [[(0, (0, 0, 300, 300))]],
                              600, 300, True, null_progress(), lambda *_: "done"),
        lambda: _build_nup(src, out, [0], params, 2, null_progress()),
    )
    for action in actions:
        with open(out, "wb") as file:
            file.write(b"existing output")
        # Simulate a library that leaves the annotation in place despite
        # returning normally; drawing the page as a form would otherwise lose it.
        with patch.object(pikepdf.Pdf, "flatten_annotations", return_value=None):
            try:
                action()
            except RuntimeError:
                pass
            else:
                raise AssertionError("imposition silently dropped the stamp")
        with open(out, "rb") as file:
            assert file.read() == b"existing output"


def test_imposition_rejects_truncated_flattened_forms():
    import pikepdf
    from tools.panels._imposition import _flatten_annots
    from tools.printing import content

    with pikepdf.new() as pdf:
        pdf.add_blank_page(page_size=(300, 300))
        page = pdf.add_blank_page(page_size=(300, 300))
        page.obj.Annots = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Widget,
            FT=pikepdf.Name.Tx, T=pikepdf.String("name"), Rect=[10, 10, 60, 30]))])

        def truncated(_source, dest, **_kwargs):
            with pikepdf.new() as partial:
                partial.add_blank_page(page_size=(300, 300))
                partial.save(dest)

        with patch.object(content, "_bake_appearances", side_effect=truncated), \
             patch.object(pikepdf.Pdf, "flatten_annotations", return_value=None):
            try:
                _flatten_annots(pdf)
            except RuntimeError:
                pass
            else:
                raise AssertionError("a truncated flattened document was accepted")
        assert len(pdf.pages) == 2 and "/Annots" in pdf.pages[1].obj


def test_booklet_failed_save_preserves_existing_destination():
    import pikepdf
    from tools.panels._imposition import _build_impose

    out = os.path.join(_TMP, "booklet_existing_output.pdf")
    with open(out, "wb") as file:
        file.write(b"existing output")

    def failed_save(_pdf, path, *_args, **_kwargs):
        with open(path, "wb") as file:
            file.write(b"partial output")
        raise OSError("save failed")

    with patch.object(pikepdf.Pdf, "save", failed_save):
        try:
            _build_impose(FX["normal"], out, [[(0, (0, 0, 300, 300))]],
                          600, 300, True, null_progress(), lambda *_: "done")
        except OSError:
            pass
        else:
            raise AssertionError("failed save was accepted")
    with open(out, "rb") as file:
        assert file.read() == b"existing output"


def test_imposition_refuses_missing_source_pages_instead_of_blank_slots():
    from tools.panels._imposition import _build_impose
    from tools.panels.nup import NUpSettings, write_nup

    out = os.path.join(_TMP, "imposition_missing_source.pdf")
    params = (600, 300, 0, 0, 0, 0, 0, 0, 300, 300, 2, 1)
    settings = NUpSettings(2, 1, 0, (0, 0, 0, 0), (0, 0),
                           (600, 300), "fit", False, False)
    for missing in (-1, 9999):
        actions = (
            lambda: _build_impose(FX["normal"], out,
                                  [[(0, (0, 0, 300, 300)),
                                    (missing, (300, 0, 600, 300))]],
                                  600, 300, True, null_progress(), lambda *_: "done"),
            lambda: _build_nup(FX["normal"], out, [0, missing], params, 2,
                               null_progress()),
            lambda: write_nup(FX["normal"], out, [0, missing], 0, settings,
                              null_progress()),
        )
        for action in actions:
            with open(out, "wb") as stream:
                stream.write(b"existing output")
            try:
                action()
            except ValueError:
                pass
            else:
                raise AssertionError(f"missing page {missing} was silently accepted")
            with open(out, "rb") as stream:
                assert stream.read() == b"existing output"


def test_nup_does_not_publish_when_source_changes_after_measurement():
    import shutil
    import tempfile
    from unittest.mock import patch
    from tools.panels import nup

    settings = nup.NUpSettings(2, 1, 0, (0, 0, 0, 0), (0, 0),
                                (600, 300), "fit", False, False)
    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        src = os.path.join(folder, 'source.pdf')
        out = os.path.join(folder, 'output.pdf')
        shutil.copyfile(FX['normal'], src)
        with open(out, 'wb') as stream:
            stream.write(b'existing output')
        real_build = nup._build_nup

        def replace_source(*args, **kwargs):
            result = real_build(*args, **kwargs)
            replacement = os.path.join(folder, 'replacement.pdf')
            shutil.copyfile(FX['normal'], replacement)
            os.replace(replacement, src)
            return result

        with patch.object(nup, '_build_nup', side_effect=replace_source):
            try:
                nup.write_nup(src, out, [0], 0, settings, null_progress())
            except ValueError:
                pass
            else:
                raise AssertionError('changed source was accepted')
        with open(out, 'rb') as stream:
            assert stream.read() == b'existing output'


def test_tools_see_the_page_manager():
    """Tools must process the document "Seiten verwalten" is showing. The page
    order, rotations and inserted pages live in an in-memory PageModel until the
    user saves; reading the file instead imposed the pre-edit document — and
    since "Leere Seite einfuegen" appends the blank to the end of the file, it
    surfaced as the back of the cover."""
    from tools._base import ensure_view_snapshot
    from tools.viewer.tab import PdfTab

    # unedited document -> the original file, no copy
    _open(FX["booklet32"])
    st = AppState.get()
    assert ensure_view_snapshot(st.current_pdf) == FX["booklet32"], \
        "an unedited document should not be rewritten"

    # 31 pages + a blank inserted after page 1 == 32 pages on screen
    src31 = os.path.join(_TMP, "booklet31.pdf")
    w = PdfWriter()
    for pg in PdfReader(FX["booklet32"], strict=False).pages[:31]:
        w.add_page(pg)
    with open(src31, "wb") as f: w.write(f)

    tab = PdfTab(src31)
    st.open_pdf(tab.pdf_path); st.page_model = tab.model
    tab._build_manage_once()
    tab.model.selected = {tab.model.order[0]}
    tab._manage_panel._insert_blank()
    assert len(tab.model.order) == 32, "the blank was not inserted"
    assert st.current_pdf == tab.pdf_path, \
        "the rebuilt file was not published — tools still read the old one"

    out = _impose(st.current_pdf, open_first=False)
    got = _booklet_halves(out)
    assert got[0] == (31, 1), \
        f"the back of the cover should carry page 31, got {got[0]}"
    assert got[1] == ("blank", 30), \
        f"the inserted blank belongs on the inside of the cover, got {got[1]}"


def test_nup_full_scale_preview_outlines_enlarged_prepared_page():
    from tools.i18n import tr

    _open(FX["normal"])
    p = _nup_panel()
    try:
        p.cols.setValue(1); p.rows.setValue(1)
        for field in p._nup_edges.fields:
            field.setValue(0.0)
        p.gap_h.setValue(0.0); p.gap_v.setValue(0.0)
        p.out_fmt.set_format(tr("Benutzerdefiniert (mm)"))
        p.out_fmt.set_custom_size(1000, 1000)
        p.full_scale.setChecked(True)
        p._grid_image = lambda *_: None

        shown = {}
        with patch("tools.panels.crop_resize.paint_boxes") as paint:
            for pct in (100, 150, 200, 50):
                paint.reset_mock()
                p._media_pct.setValue(pct)
                preview, info = p._render_preview(500, 500, 1.0)
                assert preview is not None, info
                calls = paint.call_args_list
                assert len(calls) == 1
                shown[pct] = calls[0].args[-1]

        def width(box):
            return box[2] - box[0]

        source_width = width(shown[100]["BleedBox"])
        for pct in (150, 200):
            media = shown[pct]["MediaBox"]
            assert abs(width(media) - source_width * pct / 100) < .01
            assert media == shown[pct]["CropBox"]
        # Enlargement adds page space without moving or resizing the artwork.
        for actual, expected in zip(shown[200]["BleedBox"], shown[100]["BleedBox"]):
            assert abs(actual - expected) < .01
        # Shrinking still clips the source instead of merely adding a guide.
        assert width(shown[50]["BleedBox"]) < source_width
    finally:
        p.close(); p.deleteLater(); _app.processEvents()


def test_nup_full_scale_enlargement_grows_automatic_stock():
    _open(FX["normal"])
    p = _nup_panel()
    try:
        p.cols.setValue(1); p.rows.setValue(1)
        for field in p._nup_edges.fields:
            field.setValue(0.0)
        p.gap_h.setValue(0.0); p.gap_v.setValue(0.0)
        p.full_scale.setChecked(True)
        p.out_fmt.reset()
        _sync_async(p)
        sizes = {}
        for pct in (100, 200):
            p._media_pct.setValue(pct)
            out = os.path.join(_TMP, f"nup-enlarged-{pct}.pdf")
            p.save_pdf = lambda *_args, out=out: out
            p.open_result = lambda *_args: None
            p._run_action()
            page = PdfReader(out).pages[0]
            sizes[pct] = (float(page.mediabox.width), float(page.mediabox.height))
        for actual, original in zip(sizes[200], sizes[100]):
            assert abs(actual - 2 * original) < .01
    finally:
        p.close(); p.deleteLater(); _app.processEvents()


def test_nup_at_full_scale_does_not_resize_the_page():
    """"Quellseiten in Originalgröße" places each page at its own size instead of
    scaling it to fill the slot. A4 pages 2×2 on A2 fit exactly, so every page
    must come out 210×297 mm — the same test at the default setting would show
    them enlarged to fill their quarter."""
    _open(FX["normal"])
    p = _nup_panel()
    p.cols.setValue(2); p.rows.setValue(2)
    p.out_fmt.set_format("A2  (420x594mm)")
    for w in p._nup_edges.fields: w.setValue(0.0)
    p.gap_h.setValue(0.0); p.gap_v.setValue(0.0)
    p.full_scale.setChecked(True)
    out = os.path.join(_TMP, "nup_full_scale.pdf")
    p.save_pdf = lambda *a, **k: out
    cap = {}; p.open_result = lambda path, t="": cap.update(p=path); _sync_async(p)
    p._run_action()

    d = pdfium.PdfDocument(cap["p"])
    try:
        # The placement matrix is `s 0 0 s tx ty cm`; at 100 % every s is 1.
        import pikepdf
        with pikepdf.open(cap["p"]) as pdf:
            scales = [float(operands[0]) for operands, operator
                          in pikepdf.parse_content_stream(pdf.pages[0])
                          if str(operator) == "cm"]
        assert scales and all(abs(float(s) - 1.0) < 1e-6 for s in scales), \
            f"pages were resized at 100 %: {scales}"
    finally:
        d.close()


def test_nup_at_full_scale_refuses_a_sheet_that_is_too_small():
    """A4 pages 2×2 at 100 % need A2. Asking for A4 has to be reported — with
    the size that would work — and the preview has to say the same thing rather
    than drawing something the run would refuse."""
    _open(FX["normal"])
    p = _nup_panel()
    p.cols.setValue(2); p.rows.setValue(2)
    p.out_fmt.set_format("A4  (210x297mm)")
    for w in p._nup_edges.fields: w.setValue(0.0)
    p.gap_h.setValue(0.0); p.gap_v.setValue(0.0)
    p.full_scale.setChecked(True)
    p.save_pdf = lambda *a, **k: os.path.join(_TMP, "never_full.pdf")
    _sync_async(p)
    try:
        p._run_action()
        raise AssertionError("A4 accepted for four A4 pages at 100 %")
    except ValueError as e:
        msg = str(e)
    assert "100" in msg and "420" in msg and "594" in msg, \
        f"the message should name the sheet that would work, got {msg!r}"

    pm, info = p._render_preview(400, 400, 1.0)
    assert pm is None, "preview drew a layout the run refuses"
    assert info == msg, f"preview and run disagree:\n  run     {msg!r}\n  preview {info!r}"

    # …and the same job on a big enough sheet goes through, preview included.
    p.out_fmt.set_format("A2  (420x594mm)")
    assert p._render_preview(400, 400, 1.0)[0] is not None, "A2 should be fine"


def test_nup_auto_format_is_never_rejected_at_full_scale():
    """"Wie Quellseite × Raster" sizes the sheet from the pages themselves, so at
    100 % it fits by construction. Slot and page arrive at the same number by
    two different routes, and a rounding difference must not reject the job."""
    _open(FX["normal"])
    p = _nup_panel()
    p.cols.setValue(3); p.rows.setValue(2)
    for w in p._nup_edges.fields: w.setValue(7.5)
    p.gap_h.setValue(4.0); p.gap_v.setValue(4.0)
    p.full_scale.setChecked(True)
    out = os.path.join(_TMP, "nup_auto_full.pdf")
    p.save_pdf = lambda *a, **k: out
    cap = {}; p.open_result = lambda path, t="": cap.update(p=path); _sync_async(p)
    p._run_action()
    assert cap.get("p"), "auto format was rejected at 100 %"
    assert p._render_preview(400, 400, 1.0)[0] is not None


def _impose_fmt(src, *, fmt=None, normalise=True, name="imp.pdf",
                custom_mm=None, landscape=False):
    """Run the real Broschüre panel and return the output path."""
    _open(src)
    p = ImposePanel()
    p.out_fmt.set_format(p.AUTO_FORMAT if fmt is None else fmt)
    if custom_mm:
        p.out_fmt.set_custom_size(*custom_mm)
    p.out_fmt.landscape.setChecked(landscape)
    p.norm_check.setChecked(normalise)
    out = os.path.join(_TMP, name)
    p.save_pdf = lambda *a, **k: out
    cap = {}; p.open_result = lambda path, t="": cap.update(p=path); _sync_async(p)
    p._run_action()
    return cap.get("p"), p


def test_booklet_sheet_follows_the_chosen_output_format():
    """The sheet was always twice the page and could not be stated. Choosing a
    format has to decide it — including a custom size and Querformat, the same
    way Crop/Scale and N-Up read that widget."""
    auto, _ = _impose_fmt(FX["normal"], name="imp_auto.pdf")
    d = pdfium.PdfDocument(auto)
    try:
        w, h = d[0].get_size()
    finally:
        d.close()
    assert abs(w - 2 * 595.2756) < 1.0 and abs(h - 841.8898) < 1.0, \
        f"auto should be two A4 pages wide, got {w}x{h}"

    # A3 landscape is exactly two A4 pages, and is what a booklet is printed on.
    a3, _ = _impose_fmt(FX["normal"], fmt="A3  (297x420mm)", landscape=True,
                    name="imp_a3.pdf")
    d = pdfium.PdfDocument(a3)
    try:
        w, h = d[0].get_size()
    finally:
        d.close()
    assert abs(w - 420 * MM) < 1.0 and abs(h - 297 * MM) < 1.0, \
        f"A3 landscape expected, got {w}x{h}"

    cust, _ = _impose_fmt(FX["normal"], fmt="Benutzerdefiniert (mm)",
                      custom_mm=(500.0, 300.0), name="imp_custom.pdf")
    d = pdfium.PdfDocument(cust)
    try:
        w, h = d[0].get_size()
    finally:
        d.close()
    assert abs(w - 500 * MM) < 1.0 and abs(h - 300 * MM) < 1.0, \
        f"custom size ignored, got {w}x{h}"


def test_booklet_refuses_a_sheet_too_small_for_unscaled_pages():
    """With normalising off the pages go on at their own size. That always fitted
    while the sheet was derived from them; now that it can be chosen, a sheet
    too small has to be reported rather than silently clipping the content."""
    _open(FX["normal"])
    p = ImposePanel()
    p.out_fmt.set_format("A5  (148x210mm)")
    p.norm_check.setChecked(False)
    p.save_pdf = lambda *a, **k: os.path.join(_TMP, "imp_never.pdf")
    _sync_async(p)
    try:
        p._run_action()
        raise AssertionError("A5 accepted for unscaled A4 pages")
    except ValueError as e:
        msg = str(e)
    assert "100" in msg and "420" in msg, \
        f"the message should name the sheet that would work, got {msg!r}"

    # Normalising is what makes a small sheet legitimate: the pages are fitted.
    p.norm_check.setChecked(True)
    out = os.path.join(_TMP, "imp_a5_fitted.pdf")
    p.save_pdf = lambda *a, **k: out
    cap = {}; p.open_result = lambda path, t="": cap.update(p=path)
    p._run_action()
    assert cap.get("p"), "fitted pages should go on any sheet"


def test_booklet_accounts_for_widest_and_tallest_pages_separately():
    src = os.path.join(_TMP, "booklet_mixed_dimensions.pdf")
    c = canvas.Canvas(src, pagesize=(300, 300))
    c.drawString(10, 10, "square"); c.showPage()
    c.setPageSize((500, 100))
    c.drawString(10, 10, "wide"); c.showPage(); c.save()

    output, panel = _impose_fmt(src, normalise=False, name="booklet_mixed_output.pdf")
    try:
        doc = pdfium.PdfDocument(output)
        try:
            width, height = doc[0].get_size()
        finally:
            doc.close()
        assert abs(width - 1000) < .1 and abs(height - 300) < .1

        # A sheet that holds the largest-area square still clips the wide page.
        panel.out_fmt.set_format("Benutzerdefiniert (mm)")
        panel.out_fmt.set_custom_size(600 / MM, 300 / MM)
        image, problem = panel._render_preview(400, 400, 1.0)
        assert image is None and problem
        try:
            panel._run_action()
        except ValueError:
            pass
        else:
            raise AssertionError("the wide page did not fit the selected sheet")
    finally:
        panel.close()
        panel.deleteLater()


def test_booklet_does_one_thing():
    """Grid layouts are the N-Up Layout tool's job — including 2-up, which is a
    2x1 grid in reading order. What is left here is the fold order, which is the
    whole tool, so there is no mode to pick."""
    _open(FX["normal"])
    p = ImposePanel()
    for gone in ("mode", "cols", "rows_spin", "norm_target"):
        assert not hasattr(p, gone), f"{gone} survived"
