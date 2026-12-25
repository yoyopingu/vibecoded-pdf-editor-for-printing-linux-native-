"""
Print-dialog imposition (poster, later n-up and booklet).

Kept out of test_printing.py because that module is already at the heap
limit: extra pdfium/pikepdf work in the same process segfaults later
dialog tests. tests/run.py runs each file in its own process.
"""
import os
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
import pypdfium2 as pdfium
from tests.support import _TMP, _app, _spin, _wait_for


def _poster_src(name, n=1, mark="center"):
    """A4 pages with a known mark so tiles can be told apart."""
    src = os.path.join(_TMP, name)
    c = canvas.Canvas(src, pagesize=A4)
    w, h = A4
    for i in range(n):
        c.setFillColorRGB(0, 0, 0)
        if mark == "center":
            c.rect(w / 2 - 6, h / 2 - 40, 12, 80, fill=1, stroke=0)
        elif mark == "blob":
            c.rect(w / 2 - 80, h / 2 - 80, 160, 160, fill=1, stroke=0)
        c.setFont("Helvetica", 36)
        c.drawCentredString(w / 2, 80, f"P{i + 1}")
        c.showPage()
    c.save()
    return src


def _poster_dark(path, page_i, box, scale=1.5):
    """Dark pixels in a PDF-space box (x, y_from_bottom, w, h) on one page."""
    d = pdfium.PdfDocument(path)
    try:
        page = d[page_i]
        ph = page.get_height()
        pil = page.render(scale=scale, fill_color=(255, 255, 255, 255)
                          ).to_pil().convert("L")
    finally:
        d.close()
    x, y, w, h = box
    x0 = max(0, int(x * scale))
    y0 = max(0, int((ph - y - h) * scale))
    x1 = min(pil.size[0], x0 + max(1, int(w * scale)))
    y1 = min(pil.size[1], y0 + max(1, int(h * scale)))
    crop = pil.crop((x0, y0, x1, y1))
    return sum(1 for v in crop.get_flattened_data() if v < 200)


def test_imposition_rejects_stale_page_selections():
    from tools.printing.handling import (
        build_booklet_pdf, build_nup_pdf, build_poster_pdf)

    src = _poster_src("impose_invalid_selection.pdf", n=2)
    out = os.path.join(_TMP, "impose_invalid_selection_out.pdf")
    builders = (
        lambda pages: build_poster_pdf(src, pages, A4, 100, 0, False, False, out),
        lambda pages: build_nup_pdf(src, pages, A4, 4, "h", False, False, out),
        lambda pages: build_booklet_pdf(src, pages, A4, "left", "both", 1, 0,
                                       False, out),
    )
    for build in builders:
        for pages in ([0, 2], [0, -1], [0, True], []):
            with open(out, "wb") as existing:
                existing.write(b"existing output")
            try:
                build(pages)
            except (ValueError, RuntimeError):
                pass
            else:
                raise AssertionError(f"accepted invalid selection {pages!r}")
            with open(out, "rb") as existing:
                assert existing.read() == b"existing output"


def test_poster_200_percent_a4_is_four_tiles():
    """Acrobat Poster at 200 % of A4 on A4 paper is a 2×2 — four sheets,
    each the paper's size, not one enlarged page."""
    from tools.printing.handling import build_poster_pdf, poster_grid
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    cols, rows, scale = poster_grid(A4[0], A4[1], paper[0], paper[1], 200)
    assert (cols, rows, scale) == (2, 2, 2.0), (cols, rows, scale)
    one, two = poster_grid(A4[0], A4[1], paper[0], paper[1], 100)[0:2]
    assert (one, two) == (1, 1)

    src = _poster_src("poster_200.pdf", n=1, mark="blob")
    out = os.path.join(_TMP, "poster_200_out.pdf")
    n = build_poster_pdf(src, [0], paper, 200, 0, False, False, out)
    assert n == 4, n
    r = PdfReader(out)
    assert len(r.pages) == 4
    for p in r.pages:
        w, h = float(p.mediabox.width), float(p.mediabox.height)
        assert abs(w - paper[0]) < 0.5 and abs(h - paper[1]) < 0.5, (w, h)

    src2 = _poster_src("poster_2p.pdf", n=2, mark="blob")
    out2 = os.path.join(_TMP, "poster_2p_out.pdf")
    n2 = build_poster_pdf(src2, [0, 1], paper, 200, 0, False, False, out2)
    assert n2 == 8, n2
    return "200 % A4→A4 = 4 tiles; two pages = 8"


def test_poster_overlap_shares_pixels_on_adjacent_tiles():
    """Overlap shares the join and adds tiles to preserve the outer edges."""
    from tools.printing.handling import build_poster_pdf
    from tools.pagebox import MM_TO_PT

    src = os.path.join(_TMP, "poster_overlap_shared.pdf")
    pdf = canvas.Canvas(src, pagesize=(200, 300))
    pdf.rect(53, 260, 4, 10, fill=1, stroke=0)
    pdf.showPage()
    pdf.save()
    none = os.path.join(_TMP, "poster_ov0.pdf")
    some = os.path.join(_TMP, "poster_ov20pt.pdf")
    assert build_poster_pdf(src, [0], (200, 300), 200, 0, False, False, none) == 4
    assert build_poster_pdf(
        src, [0], (200, 300), 200, 20 / MM_TO_PT, False, False, some) == 9

    # The 560 × 860 grid centers a 400 × 600 image with an inset of
    # (80, 130) from the top left. The stripe then straddles the first
    # overlap at x=190. It appears on both adjacent sheets at the same y.
    assert _poster_dark(none, 1, (4, 90, 12, 20)) < 30
    assert _poster_dark(some, 0, (184, 90, 12, 20)) > 250
    assert _poster_dark(some, 1, (4, 90, 12, 20)) > 250


def test_poster_overlap_keeps_the_bottom_right_source_corner():
    from tools.printing.handling import build_poster_pdf
    from tools.panels._shared import MM_TO_PT

    src = os.path.join(_TMP, "poster_outer_corner.pdf")
    c = canvas.Canvas(src, pagesize=(200, 300))
    c.rect(190, 2, 8, 8, fill=1, stroke=0)
    c.showPage()
    c.save()
    out = os.path.join(_TMP, "poster_outer_corner_out.pdf")
    assert build_poster_pdf(src, None, (200, 300), 200, 10,
                            False, False, out) == 9
    # Centering in the assembled grid leaves equal margins on both sides.
    overlap = 10 * MM_TO_PT
    inset_x = (200 + 2 * (200 - overlap) - 400) / 2
    inset_y = (300 + 2 * (300 - overlap) - 600) / 2
    x = 190 * 2 + inset_x - 2 * (200 - overlap)
    y = 2 * 2 + 300 - 600 - inset_y + 2 * (300 - overlap)
    assert _poster_dark(out, 8, (x, y, 16, 16), scale=2) > 800, \
        "overlap lost the bottom-right corner"


def test_poster_centres_artwork_on_a_six_sheet_a4_grid():
    from tools.printing.handling import build_poster_pdf

    paper_w, paper_h = A4
    src = os.path.join(_TMP, "poster_centred_src.pdf")
    pdf = canvas.Canvas(src, pagesize=(2.4 * paper_w, 1.6 * paper_h))
    pdf.rect(0, 0, 2.4 * paper_w, 1.6 * paper_h, fill=1, stroke=0)
    pdf.showPage()
    pdf.save()
    out = os.path.join(_TMP, "poster_centred_out.pdf")
    assert build_poster_pdf(src, None, A4, 100, 0, False, False, out) == 6

    left = 0.3 * paper_w
    bottom = 0.2 * paper_h
    assert _poster_dark(out, 0, (left - 15, paper_h / 2, 10, 10)) == 0
    assert _poster_dark(out, 0, (left + 5, paper_h / 2, 10, 10)) > 100
    assert _poster_dark(out, 2, (paper_w - left + 5, paper_h / 2, 10, 10)) == 0
    assert _poster_dark(out, 2, (paper_w - left - 15, paper_h / 2, 10, 10)) > 100
    assert _poster_dark(out, 1, (paper_w / 2, paper_h - bottom + 5, 10, 10)) == 0
    assert _poster_dark(out, 1, (paper_w / 2, paper_h - bottom - 15, 10, 10)) > 100
    assert _poster_dark(out, 4, (paper_w / 2, bottom - 15, 10, 10)) == 0
    assert _poster_dark(out, 4, (paper_w / 2, bottom + 5, 10, 10)) > 100


def test_physical_poster_fit_keeps_all_four_source_edges():
    from tools.printing.handling import build_poster_pdf
    from tools.printing.spool import FIT, _place_on_sheet

    src = os.path.join(_TMP, "poster_printable_edges.pdf")
    c = canvas.Canvas(src, pagesize=(200, 300))
    c.setFillColorRGB(0, 0, 0)
    c.rect(0, 0, 200, 4, fill=1, stroke=0)
    c.rect(0, 296, 200, 4, fill=1, stroke=0)
    c.rect(0, 0, 4, 300, fill=1, stroke=0)
    c.rect(196, 0, 4, 300, fill=1, stroke=0)
    c.showPage()
    c.save()
    tiled = os.path.join(_TMP, "poster_printable_edges_tiled.pdf")
    fitted = os.path.join(_TMP, "poster_printable_edges_fitted.pdf")
    assert build_poster_pdf(src, None, (200, 300), 100, 0,
                            False, False, tiled) == 1
    _place_on_sheet(tiled, fitted, 200, 300, FIT, 100,
                    physical=True, margin_pt=10)

    assert _poster_dark(tiled, 0, (0, 100, 5, 100), scale=2) > 100
    for band in ((0, 0, 5, 300), (195, 0, 5, 300),
                 (0, 0, 200, 5), (0, 295, 200, 5)):
        assert _poster_dark(fitted, 0, band, scale=2) == 0, band
    for patch in ((80, 15, 40, 4), (80, 281, 40, 4),
                  (10, 140, 4, 40), (186, 140, 4, 40)):
        assert _poster_dark(fitted, 0, patch, scale=2) > 100, patch


def test_poster_cut_marks_and_labels_land_on_the_tile():
    """Cut marks are strokes on the sheet (inward, so they survive the
    cut). Labels are the filename plus the A1-style tile id."""
    from tools.printing.handling import build_poster_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _poster_src("poster_marks.pdf", n=1, mark="blob")
    off = os.path.join(_TMP, "poster_marks_off.pdf")
    on = os.path.join(_TMP, "poster_marks_on.pdf")
    build_poster_pdf(src, [0], paper, 200, 0, False, False, off,
                     label_name="job.pdf")
    build_poster_pdf(src, [0], paper, 200, 0, True, True, on,
                     label_name="job.pdf")

    corner = (0, 0, 18, 18)
    assert _poster_dark(off, 0, corner, scale=2) < 8, \
        "corner was not empty without marks"
    assert _poster_dark(on, 0, corner, scale=2) > 15, \
        "cut marks did not stroke the corner"

    label = (4, paper[1] - 22, 90, 16)
    assert _poster_dark(off, 0, label, scale=2) < 8, \
        "top-left was not empty without a label"
    assert _poster_dark(on, 0, label, scale=2) > 20, \
        "filename / tile id did not land on the tile"
    return "cut marks at the corner; label job.pdf A1"


def test_poster_print_path_fits_physical_tiles_and_keeps_pdf_fixed():
    """Physical Poster gets one printable-area fit; PDF needs no hardware fit."""
    import inspect
    from tools.printing.dialog import PrintDialog
    src = inspect.getsource(PrintDialog._do_print)
    assert "build_poster_pdf" in src
    assert 'handling == "poster"' in src
    assert 'handling == "poster" and not save_pdf' in src
    assert "print_scale = (0 if" in src
    assert "print_pct = 100" in src
    assert "not as_bitmap" in src
    assert "build_nup_pdf" in src
    assert "build_booklet_pdf" in src
    assert 'handling in ("poster", "nup", "booklet")' in src
    assert "duplex_check.setChecked" not in src
    return "physical poster tiles fit once; PDF and other imposed jobs stay fixed"


def test_poster_preview_navigates_pdf_pages_and_counts_the_current_grid():
    from tools.viewer.tab import PdfTab
    from tools.printing.dialog import PDF_PRINTER, PrintDialog

    src = _poster_src("poster_dlg.pdf", n=2, mark="blob")
    tab = PdfTab(src)
    dlg = PrintDialog(tab.pdf_path, tab.model, tab)
    try:
        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(PDF_PRINTER))
        dlg.paper_combo.setCurrentIndex(dlg.paper_combo.findData("A4"))
        dlg._set_orient_idx(1)
        dlg._handling_bar.setCurrentIndex(1)
        dlg.poster_pct.setValue(200)
        dlg.poster_overlap.setValue(3)
        pv = dlg._preview
        assert _wait_for(lambda: pv._pixmap is not None)
        assert dlg._handling_panes["poster"].isVisibleTo(dlg)
        assert "9 Blatt (3 × 3)" in pv._info_lbl.text()
        assert pv._page_lbl.text() == "Seite 1 / 2"
        assert pv._nav_count() == 2
        pv._next_page()
        assert _wait_for(lambda: set(pv._images) == {1})
        assert pv._page_lbl.text() == "Seite 2 / 2"
        assert "9 Blatt (3 × 3)" in pv._info_lbl.text()
        assert not pv._next_btn.isEnabled()
        dlg.poster_overlap.setValue(0)
        assert "4 Blatt (2 × 2)" in pv._info_lbl.text()
    finally:
        dlg.close()
        tab.deleteLater()
        _app.processEvents()


def _nup_marked(name, n=4):
    """A4 pages with a 40 pt square in a distinct corner: TL, TR, BL, BR, …"""
    src = os.path.join(_TMP, name)
    c = canvas.Canvas(src, pagesize=A4)
    w, h = A4
    corners = (
        (20, h - 60), (w - 60, h - 60),
        (20, 20), (w - 60, 20),
    )
    for i in range(n):
        x, y = corners[i % 4]
        c.setFillColorRGB(0, 0, 0)
        c.rect(x, y, 40, 40, fill=1, stroke=0)
        c.setFont("Helvetica", 48)
        c.drawCentredString(w / 2, h / 2, f"P{i + 1}")
        c.showPage()
    c.save()
    return src


def _nup_slot_patch(paper, slot_i, where, scale=1.5):
    """A PDF-space box inside slot `slot_i` ('tl' or 'br')."""
    from tools.panels.nup import _nup_slot_rects
    from tools.printing.handling import _nup_params
    params = _nup_params(paper[0], paper[1], 2, 2)
    x0, y0, x1, y1 = _nup_slot_rects(params, 4)[slot_i]
    pad = 8
    side = 28
    if where == "tl":
        return (x0 + pad, y1 - pad - side, side, side)
    return (x1 - pad - side, y0 + pad, side, side)


def test_nup_eight_pages_at_four_up_is_two_sheets():
    """8 pages at 4-up is two sheets, each the chosen paper."""
    from tools.printing.handling import build_nup_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _nup_marked("nup_8.pdf", n=8)
    out = os.path.join(_TMP, "nup_8_out.pdf")
    n = build_nup_pdf(src, None, paper, 4, "h", False, False, out)
    assert n == 2, n
    r = PdfReader(out)
    assert len(r.pages) == 2
    for p in r.pages:
        w, h = float(p.mediabox.width), float(p.mediabox.height)
        assert abs(w - paper[0]) < 0.5 and abs(h - paper[1]) < 0.5, (w, h)
    return "8 pages at 4-up → 2 A4 sheets"


def test_nup_horizontal_reversed_puts_the_last_page_top_left():
    """Order `hr` reverses the sheet's page block: visual top-left is
    page 4 of a 4-up, whose mark sits in the bottom-right of that slot."""
    from tools.printing.handling import build_nup_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _nup_marked("nup_hr_src.pdf", n=4)
    h_out = os.path.join(_TMP, "nup_h_out.pdf")
    hr_out = os.path.join(_TMP, "nup_hr_out.pdf")
    assert build_nup_pdf(src, None, paper, 4, "h", False, False, h_out) == 1
    assert build_nup_pdf(src, None, paper, 4, "hr", False, False, hr_out) == 1

    tl = _nup_slot_patch(paper, 0, "tl")
    br = _nup_slot_patch(paper, 0, "br")
    assert _poster_dark(h_out, 0, tl) > 40, "horizontal did not put P1 top-left"
    assert _poster_dark(h_out, 0, br) < 20, "horizontal leaked P4 into top-left"
    assert _poster_dark(hr_out, 0, br) > 40, "hr did not put P4 top-left"
    assert _poster_dark(hr_out, 0, tl) < 20, "hr left P1 in top-left"
    return "hr reverses the 4-up so P4 sits top-left"


def test_nup_border_off_omits_the_slot_stroke():
    """Seitenrahmen is a hairline around occupied slots. Off means the
    slot edge is empty when the page content sits in the middle."""
    from tools.printing.handling import build_nup_pdf, _nup_params
    from tools.panels.nup import _nup_slot_rects
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _poster_src("nup_border.pdf", n=1, mark="blob")
    off = os.path.join(_TMP, "nup_border_off.pdf")
    on = os.path.join(_TMP, "nup_border_on.pdf")
    build_nup_pdf(src, None, paper, 4, "h", False, False, off)
    build_nup_pdf(src, None, paper, 4, "h", True, False, on)

    x0, y0, x1, y1 = _nup_slot_rects(_nup_params(paper[0], paper[1], 2, 2), 4)[0]
    # A thin strip on the slot's left edge — content is a centre blob.
    edge = (x0 - 1, y0 + 20, 3, y1 - y0 - 40)
    assert _poster_dark(off, 0, edge, scale=2) < 15, "slot edge was inked without a border"
    assert _poster_dark(on, 0, edge, scale=2) > 20, "Seitenrahmen did not stroke the slot"
    return "border off omits the slot stroke"


def test_nup_applies_comments_and_forms_per_source_page():
    """Comments & Forms run on the source pages before they are packed.
    A filled field that only lived as /V must still show on the sheet."""
    from tests.printing_support import _form_pdf
    from tools.printing.content import DOCUMENT, prepare_print_pdf
    from tools.printing.handling import build_nup_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    filled = _form_pdf("nup_form.pdf")
    empty = _form_pdf("nup_form_empty.pdf", value=None)
    prep = os.path.join(_TMP, "nup_form_prep.pdf")
    prepare_print_pdf(filled, prep, DOCUMENT)
    out = os.path.join(_TMP, "nup_form_out.pdf")
    empty_out = os.path.join(_TMP, "nup_form_empty_out.pdf")
    build_nup_pdf(prep, None, paper, 2, "h", False, False, out)
    build_nup_pdf(empty, None, paper, 2, "h", False, False, empty_out)
    # The field sits in the upper half of the left slot on a 2-up.
    left = (20, paper[1] * 0.45, paper[0] * 0.45, paper[1] * 0.45)
    inked = _poster_dark(out, 0, left, scale=1.5)
    blank = _poster_dark(empty_out, 0, left, scale=1.5)
    assert inked > blank + 80, (
        f"filled n-up has {inked} dark px, empty {blank} — the value was lost")
    return f"filled field survives 2-up ({inked} vs {blank})"


def test_nup_preview_walks_sheets():
    """Mehrere caption and Bogen nav follow the concept; 4-up of a
    handful of pages is more than one sheet."""
    from tools.viewer.tab import PdfTab
    from tools.printing.dialog import PrintDialog

    src = _nup_marked("nup_dlg.pdf", n=8)
    tab = PdfTab(src)
    dlg = PrintDialog(tab.pdf_path, tab.model, tab)
    try:
        idx = dlg.paper_combo.findData("A4")
        if idx < 0:
            dlg.paper_combo.addItem("A4", "A4")
            idx = dlg.paper_combo.findData("A4")
        dlg.paper_combo.setCurrentIndex(idx)
        dlg._handling_bar.setCurrentIndex(2)
        _spin(15)
        assert dlg.handling == "nup"
        cap = dlg._preview._info_lbl.text()
        assert "4" in cap and "Bogen" in dlg._preview._page_lbl.text(), (
            cap, dlg._preview._page_lbl.text())
        assert dlg._preview._nav_count() == 2
        dlg._preview._next_page()
        _spin(5)
        assert "2" in dlg._preview._page_lbl.text()
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()
    return "preview walks 2 sheets at 4-up of 8 pages"


def _grey_booklet(name, n):
    """n A4 pages, each a unique grey so an imposed half identifies its source."""
    from tests.support import _BK_GREY
    src = os.path.join(_TMP, name)
    w, h = A4
    c = canvas.Canvas(src, pagesize=A4)
    for i in range(n):
        c.setFillGray(_BK_GREY(i))
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.setFillGray(0.0)
        c.rect(0, 0, w, h * 0.05, fill=1, stroke=0)
        c.showPage()
    c.save()
    return src


def test_booklet_eight_pages_is_four_faces_left_bind():
    """8 pages saddle-stitch to 4 faces (2 sheets duplex). Left bind puts
    page 8 beside page 1 on the outer sheet — the Broschüre tool's order."""
    from tests.test_tools_nup import _booklet_halves
    from tools.printing.handling import build_booklet_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _grey_booklet("bk8.pdf", 8)
    out = os.path.join(_TMP, "bk8_left.pdf")
    n = build_booklet_pdf(src, None, paper, "left", "both", 1, 0, True, out)
    assert n == 4, n
    r = PdfReader(out)
    assert len(r.pages) == 4
    w, h = float(r.pages[0].mediabox.width), float(r.pages[0].mediabox.height)
    assert w > h, f"booklet sheet should be landscape, got {w:.0f}x{h:.0f}"
    got = _booklet_halves(out)
    assert got[0] == (8, 1), got
    assert got[1] == (2, 7), got
    return f"8 pages left bind → {got[:2]}…"


def test_booklet_right_bind_swaps_the_pair():
    """Bindung rechts is the same saddle-stitch with each pair swapped."""
    from tests.test_tools_nup import _booklet_halves
    from tools.printing.handling import build_booklet_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _grey_booklet("bk8r.pdf", 8)
    out = os.path.join(_TMP, "bk8_right.pdf")
    build_booklet_pdf(src, None, paper, "right", "both", 1, 0, True, out)
    got = _booklet_halves(out)
    assert got[0] == (1, 8), got
    assert got[1] == (7, 2), got
    return "right bind: 1|8 on the outer sheet"


def test_booklet_front_only_emits_half_the_faces():
    """Nur Vorderseite is the front of each physical sheet, not a
    different imposition."""
    from tests.test_tools_nup import _booklet_halves
    from tools.printing.handling import build_booklet_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _grey_booklet("bk8f.pdf", 8)
    out = os.path.join(_TMP, "bk8_front.pdf")
    n = build_booklet_pdf(src, None, paper, "left", "front", 1, 0, True, out)
    assert n == 2, n
    got = _booklet_halves(out)
    assert got == [(8, 1), (6, 3)], got
    return "front-only: 2 faces, the two fronts"


def test_booklet_pads_to_a_multiple_of_four():
    """A folded sheet carries four pages. 5 source pages become 4 faces
    with blank slots, the same padding the Broschüre tool uses."""
    from tests.test_tools_nup import _booklet_halves
    from tools.printing.handling import build_booklet_pdf
    from tools.printing.spool import paper_size_pt

    paper = paper_size_pt("A4")
    src = _grey_booklet("bk5.pdf", 5)
    out = os.path.join(_TMP, "bk5_out.pdf")
    n = build_booklet_pdf(src, None, paper, "left", "both", 1, 0, True, out)
    assert n == 4, n
    got = _booklet_halves(out)
    assert got[0] == ("blank", 1), got
    return f"5 pages pad to 4 faces: {got[0]}"


def test_booklet_preview_shows_the_outer_spread():
    """Broschüre preview: landscape spread, left bind 8|1 on Bogen 1."""
    from tools.viewer.tab import PdfTab
    from tools.printing.dialog import PrintDialog

    src = _nup_marked("bk_dlg.pdf", n=8)
    tab = PdfTab(src)
    dlg = PrintDialog(tab.pdf_path, tab.model, tab)
    try:
        idx = dlg.paper_combo.findData("A4")
        if idx < 0:
            dlg.paper_combo.addItem("A4", "A4")
            idx = dlg.paper_combo.findData("A4")
        dlg.paper_combo.setCurrentIndex(idx)
        dlg._handling_bar.setCurrentIndex(3)
        _spin(15)
        assert dlg.handling == "booklet"
        assert dlg.booklet_bind.currentData() == "left"
        cap = dlg._preview._info_lbl.text()
        assert "Broschüre" in cap, cap
        assert "Bogen" in dlg._preview._page_lbl.text()
        before = dlg.duplex_check.isChecked()
        dlg._handling_bar.setCurrentIndex(0)
        dlg._handling_bar.setCurrentIndex(3)
        _spin(5)
        assert dlg.duplex_check.isChecked() == before, \
            "Broschüre must not silently tick Beidseitig"
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()
    return "preview Broschüre caption and Bogen nav"


def test_poster_labels_identify_each_source_page_and_share_text_sanitising():
    from tools.printing.handling import build_poster_pdf, pdf_label_text
    from tools.printing.spool import paper_size_pt

    src = _poster_src("poster_unique_labels.pdf", n=2, mark="blob")
    out = os.path.join(_TMP, "poster_unique_labels_out.pdf")
    build_poster_pdf(src, None, paper_size_pt("A4"), 200, 0, False, True, out,
                     page_labels=["first.pdf  p.1", "second.pdf  p.2"])
    with PdfReader(out) as reader:
        texts = [" ".join((page.extract_text() or "").split())
                 for page in reader.pages]
    assert "first.pdf p.1 A1" in texts[0], texts[0]
    assert "second.pdf p.2 A1" in texts[4], texts[4]
    assert texts[0] != texts[4]
    assert pdf_label_text("müller-🖨.pdf") == "müller-?.pdf"


def test_imposition_rejects_unknown_paper_instead_of_using_source_size():
    from tools.printing.handling import (
        build_poster_pdf, build_nup_pdf, build_booklet_pdf)

    src = _poster_src("imposition_requires_paper.pdf")
    calls = (
        lambda dest: build_poster_pdf(src, None, None, 200, 0, False, False, dest),
        lambda dest: build_nup_pdf(src, None, None, 4, "h", False, False, dest),
        lambda dest: build_booklet_pdf(src, None, None, "left", "both", 1, 0,
                                       False, dest),
    )
    for i, call in enumerate(calls):
        try:
            call(os.path.join(_TMP, f"imposition_no_paper_{i}.pdf"))
        except ValueError as exc:
            assert "known paper size" in str(exc)
        else:
            raise AssertionError("imposition accepted an unknown paper size")


def test_imposition_reports_sheet_progress_and_stops_on_cancellation():
    from tools.jobs import Cancelled
    from tools.printing.handling import build_poster_pdf, build_nup_pdf
    from tools.printing.progress import PageProgress
    from tools.printing.spool import paper_size_pt

    class Reporter:
        def __init__(self, fail_after):
            self.fail_after = fail_after
            self.checks = 0
            self.cancelled = False
            self.events = []

        def __call__(self, message):
            self.events.append(message)

        def check(self):
            self.checks += 1
            if self.checks > self.fail_after:
                self.cancelled = True
                raise Cancelled()

    src = _poster_src("poster_cancel.pdf", n=2, mark="blob")
    reporter = Reporter(5)
    try:
        build_poster_pdf(src, None, paper_size_pt("A4"), 200, 0,
                         False, False, os.path.join(_TMP, "poster_cancel_out.pdf"),
                         progress=reporter)
    except Cancelled:
        pass
    else:
        raise AssertionError("poster ignored cancellation")
    assert any(isinstance(event, PageProgress) and event.sheet
               for event in reporter.events)

    src = _nup_marked("nup_cancel.pdf", n=8)
    reporter = Reporter(4)
    try:
        build_nup_pdf(src, None, paper_size_pt("A4"), 4, "h", False, False,
                      os.path.join(_TMP, "nup_cancel_out.pdf"), progress=reporter)
    except Cancelled:
        pass
    else:
        raise AssertionError("n-up ignored cancellation")
    assert any(isinstance(event, PageProgress) and event.sheet
               for event in reporter.events)
