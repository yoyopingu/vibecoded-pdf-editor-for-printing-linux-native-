"""
Placing a page into a slot on a sheet. Shared by Broschüre and N-Up.
"""

# A page is "too big" for its slot only past this much of a point, so a sheet
# sized from the very pages it has to hold — where slot and page are the same
# number arrived at by two different routes — is never rejected for a rounding
# difference. A PDF stores its boxes to four decimals, which is enough for two
# A4 pages side by side to measure 420.00000006 mm rather than 420.
FIT_EPS_PT = 0.01


def require_source_page(index, page_count):
    """Reject stale selections; only None represents intentional padding."""
    if not isinstance(index, int) or not 0 <= index < page_count:
        from tools.i18n import tr
        raise ValueError(tr("Eine oder mehrere Seiten konnten nicht gelesen werden."))


def fits_at_full_scale(page_w, page_h, slot_w, slot_h):
    """Whether a page of this size goes into that slot without being shrunk."""
    return page_w <= slot_w + FIT_EPS_PT and page_h <= slot_h + FIT_EPS_PT


def full_scale_problem(page_w, page_h, slot_w, slot_h, need_w, need_h):
    """Why the pages will not fit at 100 %, as a ready-to-show sentence, or None.

    Shared by N-Up and Broschüre because both place a page into a rectangle
    without scaling it, and both have to refuse the same jobs in the same
    words. Each works out `need_w`/`need_h` — the sheet that would hold them —
    its own way, because a grid and a folded sheet arrive at it differently.
    """
    from tools.i18n import tr
    from tools.pagebox import MM_TO_PT
    import math
    if fits_at_full_scale(page_w, page_h, slot_w, slot_h):
        return None
    mm = lambda pt: pt / MM_TO_PT
    # Round the requirement up to a whole millimetre, but ignore anything
    # inside the tolerance above — otherwise a job that fits on 420 mm asks
    # the operator for 421.
    up = lambda pt: math.ceil(mm(pt) - mm(FIT_EPS_PT))
    return tr("Bei 100 % ist kein Platz: Seite {p0}×{p1} mm, Feld {p2}×{p3} mm. "
              "Nötig wäre ein Ausgabeformat von mindestens {p4}×{p5} mm.").format(
        p0=round(mm(page_w)), p1=round(mm(page_h)),
        p2=round(mm(max(slot_w, 0))), p3=round(mm(max(slot_h, 0))),
        p4=up(need_w), p5=up(need_h))



_ROT_MATRIX = {0: (1.0, 0.0, 0.0, 1.0), 90:  (0.0, -1.0, 1.0, 0.0),
               180: (-1.0, 0.0, 0.0, -1.0), 270: (0.0, 1.0, -1.0, 0.0)}


def form_factory(src_doc):
    """A memoized page -> Form XObject converter for one open document.

    N-Up and Broschüre both turn each source page into a Form XObject once
    and reuse it across every slot and sheet it is placed in, and both did
    so with the same fourteen-line inner function — this is that function,
    factored out once instead of kept in step by hand in two files.

    Two things are pinned deliberately, in the Form XObject this builds:
      * the BBox is the page's *visible* box (CropBox clipped to MediaBox).
        as_form_xobject would otherwise take TrimBox → CropBox → MediaBox
        verbatim, so a print PDF's bleed TrimBox — or a stale CropBox left
        behind by an earlier crop — decided the layout and pushed the
        content off-centre, showing something different from the preview.
      * /Rotate is applied through our own exact matrix instead of qpdf's,
        which truncates the rotation offset to whole points.

    Returns a `form_for(page_i) -> (form_xobject, visible_box, rotate)`
    function, closed over a cache private to this call — forms from one
    document are never reused for another.
    """
    from pikepdf import Array
    from tools.pagebox import _inherited_rotate, _visible_box

    forms = {}

    def form_for(page_i):
        if page_i not in forms:
            page = src_doc.pages[page_i]
            box  = _visible_box(page)
            arr  = Array([float(v) for v in box])
            page.obj["/CropBox"] = arr
            page.obj["/TrimBox"] = arr
            for key in ("/BleedBox", "/ArtBox"):
                if key in page.obj: del page.obj[key]
            rot = _inherited_rotate(page)
            fx  = page.as_form_xobject(handle_transformations=False)
            fx["/Matrix"] = Array(list(_ROT_MATRIX[rot if rot % 90 == 0 else 0]) + [0.0, 0.0])
            forms[page_i] = (fx, box, rot)
        return forms[page_i]

    return form_for


def _slot_placement(box, rot, rect, fixed_scale=None):
    """Matrix that fits a page into a slot: scale it to fit `rect` keeping its
    aspect ratio, and centre it there. `box` is the page's visible rectangle,
    `rot` its /Rotate. Returns (scale, tx, ty) for a ``s 0 0 s tx ty cm``, applied
    after the rotation matrix — i.e. exactly the placement pikepdf's add_overlay
    performs, but computed in full precision. qpdf writes that matrix rounded to
    five decimals and truncates the rotation offset to a whole point, which left
    the content up to ~1.5pt off-centre in its slot — small, but this is a print
    tool and it showed up as visibly uneven margins.

    `fixed_scale` places the page at that scale instead of fitting it (still
    centred) — what the Broschüre tool does when normalising is switched off."""
    x0, y0, x1, y1 = box
    a, b, c, d = _ROT_MATRIX[rot % 360 if rot % 90 == 0 else 0]
    pts = [(a * x + c * y, b * x + d * y) for x in (x0, x1) for y in (y0, y1)]
    bx0 = min(p[0] for p in pts); bx1 = max(p[0] for p in pts)
    by0 = min(p[1] for p in pts); by1 = max(p[1] for p in pts)
    bw  = max(bx1 - bx0, 1e-6);   bh  = max(by1 - by0, 1e-6)
    rx0, ry0, rx1, ry1 = rect
    s  = min((rx1 - rx0) / bw, (ry1 - ry0) / bh) if fixed_scale is None else fixed_scale
    tx = rx0 + ((rx1 - rx0) - bw * s) / 2.0 - bx0 * s
    ty = ry0 + ((ry1 - ry0) - bh * s) / 2.0 - by0 * s
    return s, tx, ty


def _flatten_annots(doc):
    """Bake annotation appearances (stamps, signatures, filled form fields) into
    the page content.

    Imposition turns every source page into a Form XObject, and an XObject
    carries content only — annotations stay behind on the page that is being
    left behind. Anything the user could see but that lived in an /AP stream
    would silently vanish from the printed sheet.

    pikepdf.flatten_annotations refuses to run while NeedAppearances is
    set, and even with it cleared it only bakes an appearance that is
    already there. A form filled by pypdf/pdftk has the value and not
    the stream — the same file the viewer used to show empty. pdfium
    regenerates the appearances first, the way the print path does.
    """
    if not any("/Annots" in p.obj for p in doc.pages):
        return
    import logging
    import os
    import tempfile
    import pikepdf
    from tools.ghostscript import unlink
    from tools.i18n import tr
    from tools.printing.content import _bake_appearances, _ensure_form_for_print

    def unflattened(pdf):
        # Links without an appearance and popup containers have no page
        # artwork. Invisible, hidden and NoView annotations are not part of
        # the screen view either. Other annotations would be lost in the form.
        for page in pdf.pages:
            for annot in page.obj.get("/Annots", []):
                subtype = str(annot.get("/Subtype", ""))
                flags = int(annot.get("/F", 0))
                no_artwork = (subtype == "/Popup" or
                              (subtype == "/Link" and "/AP" not in annot))
                if not no_artwork and not flags & (1 | 2 | 32):
                    return True
        return False

    src = dst = None
    try:
        fd, src = tempfile.mkstemp(suffix="_imp_src.pdf"); os.close(fd)
        fd, dst = tempfile.mkstemp(suffix="_imp_dst.pdf"); os.close(fd)
        has_form = _ensure_form_for_print(doc)
        doc.save(src)
        if has_form:
            try:
                _bake_appearances(src, dst, printing=False)
                with pikepdf.open(dst) as baked:
                    if len(doc.pages) != len(baked.pages) or unflattened(baked):
                        raise RuntimeError("incomplete annotation flattening")
                    for i in range(len(doc.pages)):
                        doc.pages[i] = baked.pages[i]
                return
            except Exception:
                logging.debug("imposition: pdfium flatten failed, "
                              "falling back to pikepdf", exc_info=True)
        try:
            acro = doc.Root.get("/AcroForm")
            if acro is not None and "/NeedAppearances" in acro:
                del acro["/NeedAppearances"]
            doc.flatten_annotations("all")
            if unflattened(doc):
                raise RuntimeError("annotations have no usable appearance")
        except Exception as exc:
            raise RuntimeError(tr(
                "Ausgewählte Stempel oder Markierungen konnten nicht "
                "für den Druck übernommen werden.")) from exc
    finally:
        unlink(src, dst)


def _booklet_sides(n_pages):
    """Saddle-stitch imposition order for `n_pages` source pages.

    Returns one list per printed sheet side — [left, right] as 0-based source
    page indexes, None for a blank — ordered front, back, front, back … so the
    result prints duplex and folds into a booklet. Padded to a multiple of four
    because a folded sheet always carries four pages."""
    n = n_pages
    while n % 4:
        n += 1
    sides = []
    for k in range(1, n // 4 + 1):
        sides.append([n - 2 * k + 1, 2 * k - 2])
        sides.append([2 * k - 1, n - 2 * k])
    return [[(i if i < n_pages else None) for i in side] for side in sides]


def _largest_size(sizes):
    """The dimensions required to hold every displayed page unscaled."""
    sizes = list(sizes)
    if not sizes:
        return 595.28, 841.89
    # The widest and tallest pages need not be the same page. Choosing by
    # area can let a smaller-area page overflow an unscaled booklet slot.
    return max(w for w, _ in sizes), max(h for _, h in sizes)


def _largest_page(doc):
    """Dimensions that hold all displayed pages in the booklet."""
    from tools.pagebox import _visible_size
    return _largest_size(_visible_size(p) for p in doc.pages)


def _build_impose(src, out, sheets, sheet_w, sheet_h, fit, report, summary, *,
                  sheet_progress=None):
    """Render saddle-stitch sheets with the shared Form-XObject engine."""
    import os
    import tempfile

    # A failed save or cancellation must leave an existing destination intact.
    # Keep staging on the destination filesystem for the final atomic rename.
    with tempfile.TemporaryDirectory(prefix=".folio-booklet-",
                                     dir=os.path.dirname(os.path.abspath(out))) as stage:
        candidate = os.path.join(stage, "result.pdf")
        _, message = _build_impose_staged(
            src, candidate, sheets, sheet_w, sheet_h, fit, report, summary,
            sheet_progress=sheet_progress)
        check = getattr(report, "check", None)
        if check is not None:
            check()
        os.replace(candidate, out)
    return out, message


def _build_impose_staged(src, out, sheets, sheet_w, sheet_h, fit, report, summary, *,
                         sheet_progress=None):
    from pikepdf import Pdf, Page, Stream, Name
    from tools.i18n import tr
    src_doc = Pdf.open(src)
    out_doc = None
    try:
        _flatten_annots(src_doc)
        out_doc = Pdf.new()
        form_for = form_factory(src_doc)
        placed = 0
        for sheet_i, slots in enumerate(sheets):
            check = getattr(report, "check", None)
            if check is not None:
                check()
            report(f"{tr('Blatt')} {sheet_i + 1} / {len(sheets)} …")
            if sheet_progress is not None:
                sheet_progress(sheet_i, len(sheets), 0)
            sheet = Page(out_doc.add_blank_page(page_size=(sheet_w, sheet_h)))
            names = {}
            for page_i, rect in slots:
                check = getattr(report, "check", None)
                if check is not None:
                    check()
                if page_i is None:
                    continue
                require_source_page(page_i, len(src_doc.pages))
                fx, box, rot = form_for(page_i)
                s, tx, ty = _slot_placement(
                    box, rot, rect, fixed_scale=None if fit else 1.0)
                if page_i not in names:
                    names[page_i] = sheet.add_resource(fx, Name.XObject, prefix="Imp")
                sheet.contents_add(Stream(out_doc,
                    f"q {s:.6f} 0 0 {s:.6f} {tx:.6f} {ty:.6f} cm {names[page_i]} Do Q\n"
                    .encode("latin-1")))
                placed += 1
            sheet.contents_coalesce()
            if sheet_progress is not None:
                sheet_progress(sheet_i, len(sheets), 1)
        report(tr("Schreibe Datei …"))
        check = getattr(report, "check", None)
        if check is not None:
            check()
        out_doc.save(out)
        return out, summary(placed, len(sheets))
    finally:
        src_doc.close()
        if out_doc is not None:
            out_doc.close()
