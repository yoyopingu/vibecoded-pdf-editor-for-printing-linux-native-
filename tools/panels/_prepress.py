"""
What a PDF brings with it that decides whether it can go on a press.

Read-only: nothing here changes a file. "Druckvorstufenpruefung" turns these
into a report, and the PDF/X export uses the same answers to decide what to
say about what it did — one module so the two can never disagree about
whether a file was ready.

The four questions a print shop actually asks of an incoming file:

  * **Where does it trim?** The TrimBox is where the guillotine goes. No
    TrimBox means no declared trim and no bleed, which is fine for a flyer
    that ends at the paper edge and wrong for anything that bleeds.
  * **Are the fonts in it?** A font that is only referenced gets substituted
    at the RIP, and the substitute has different metrics — the text reflows on
    the plate, not on screen.
  * **Is there enough image resolution?** Below about 300 dpi an image is
    visibly soft in print, and the file cannot be fixed after the fact.
  * **What colour is it in?** RGB has to be separated before it can be
    printed; the question is only whether the shop does it or the customer.
"""
import logging
import math

from tools.i18n import tr
from tools.panels._shared import MM_TO_PT, _visible_box


# A page walk that renders nothing still costs time on a long document, and
# the report is wanted while someone waits at a counter.
MAX_PAGES = 200

# The PDF/X profiles this application can write.
#
# Lives here rather than in the export panel because three places need it —
# the export, the settings dialog that chooses it, and the report that says
# what it will do to a file. Putting it in the panel meant the settings dialog
# importing the panel while the panel imported the settings.
#
# The X-3 string is the PDF 1.3 revision, because that is the version
# Ghostscript's -dPDFX actually writes; claiming the 1.4-based :2003 over a
# 1.3 file would be a version string outrunning its own document.
PDFX_STANDARDS = {
    "x4": ("PDF/X-4", "PDF/X-4 — moderne Pressen, Transparenz bleibt erhalten"),
    "x3": ("PDF/X-3:2002", "PDF/X-3 — aeltere RIPs, Transparenz wird reduziert"),
}
DEFAULT_STANDARD = "x4"


def standard_of(key):
    """(key, version string, label) for a stored setting, defaulting to X-4."""
    key = key if key in PDFX_STANDARDS else DEFAULT_STANDARD
    return (key,) + PDFX_STANDARDS[key]


# Below this an image is visibly soft in print, and no later step can fix it.
# Deliberately not the export's downsampling setting: that one is a *ceiling*
# on detail worth keeping, this is the *floor* under which there is not enough.
# They are different questions and conflating them made the report flag every
# correctly prepared 300 dpi photograph.
MIN_PRESS_DPI = 300


def _page_user_unit(page):
    """Physical points per page-space unit, relative to the default unit."""
    unit = float(page.obj.get("/UserUnit", 1))
    if not math.isfinite(unit) or unit <= 0:
        raise ValueError("invalid page /UserUnit")
    return unit


def page_bleed(path):
    """(pages measured, bleed in mm per page, pages with no TrimBox).

    Measure from the TrimBox to the declared BleedBox, clipped to the
    visible sheet. The slug outside BleedBox can carry marks, so counting it
    as bleed would pass a job whose artwork stops right at the cut.
    """
    import pikepdf
    bleeds, untrimmed, measured = [], [], 0
    with pikepdf.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            if i >= MAX_PAGES:
                break
            measured += 1
            if "/TrimBox" not in page.obj:
                untrimmed.append(i + 1)
                continue
            x0, y0, x1, y1 = _visible_box(page)
            try:
                unit = _page_user_unit(page)
                t = [float(v) for v in page.obj["/TrimBox"]]
                if len(t) != 4 or not all(math.isfinite(v) for v in t):
                    raise ValueError("invalid TrimBox")
                if "/BleedBox" in page.obj:
                    bx0, by0, bx1, by1 = map(float, page.obj["/BleedBox"])
                    x0, y0 = max(x0, min(bx0, bx1)), max(y0, min(by0, by1))
                    x1, y1 = min(x1, max(bx0, bx1)), min(y1, max(by0, by1))
            except (TypeError, ValueError):
                logging.debug("unreadable TrimBox on page %d of %s", i + 1, path)
                untrimmed.append(i + 1)
                continue
            tx0, ty0 = min(t[0], t[2]), min(t[1], t[3])
            tx1, ty1 = max(t[0], t[2]), max(t[1], t[3])
            gap = min(tx0 - x0, ty0 - y0, x1 - tx1, y1 - ty1)
            bleeds.append(max(0.0, gap) * unit / MM_TO_PT)
    return measured, bleeds, untrimmed


def unembedded_fonts(path, *, page_index=None, max_pages=MAX_PAGES):
    """Names of fonts the file only references.

    A base-14 font like Helvetica carries no /FontDescriptor at all, which is
    the commonest case: it looks fine in every viewer, because every viewer
    has a Helvetica, and then the RIP picks a different one.
    """
    import pikepdf
    missing = set()

    def check(font, seen, depth):
        if depth > 64:
            raise ValueError("font nesting exceeds 64 levels")
        identity = getattr(font, "objgen", (0, 0))
        if identity != (0, 0):
            if identity in seen:
                return
            seen.add(identity)
        if str(font.get("/Subtype", "")) == "/Type3":
            # Type 3 glyphs are PDF content streams, not a /FontFile in a
            # descriptor. Their own resources may in turn reference fonts.
            procedures = font.get("/CharProcs")
            if not procedures or not all(isinstance(proc, pikepdf.Stream)
                                         for proc in procedures.values()):
                raise ValueError("invalid Type 3 glyph procedures")
            check_resources(font.get("/Resources"), seen, depth + 1)
            return
        descriptor = font.get("/FontDescriptor")
        if descriptor is None:
            children = font.get("/DescendantFonts") or []
            if children:
                for child in children:
                    check(child, seen, depth + 1)
                return
            missing.add(str(font.get("/BaseFont", "?")).lstrip("/"))
            return
        if not any(k in descriptor for k in ("/FontFile", "/FontFile2", "/FontFile3")):
            missing.add(str(font.get("/BaseFont", "?")).lstrip("/"))

    def check_resources(resources, seen, depth=0):
        if resources is None:
            return
        if depth > 64:
            raise ValueError("resource nesting exceeds 64 levels")
        identity = getattr(resources, "objgen", (0, 0))
        if identity != (0, 0):
            if identity in seen:
                return
            seen.add(identity)
        for font in (resources.get("/Font") or {}).values():
            check(font, seen, depth + 1)

        def nested(obj):
            object_id = getattr(obj, "objgen", (0, 0))
            if object_id != (0, 0):
                if object_id in seen:
                    return
                seen.add(object_id)
            check_resources(obj.get("/Resources"), seen, depth + 1)

        # Text can live inside form XObjects or tiling patterns, not only in
        # the page's immediate font dictionary. Shared and cyclic resources
        # must be visited once without recursively looping forever.
        for obj in (resources.get("/XObject") or {}).values():
            if str(obj.get("/Subtype", "")) == "/Form":
                nested(obj)
        for pattern in (resources.get("/Pattern") or {}).values():
            nested(pattern)

    with pikepdf.open(path) as pdf:
        if page_index is None:
            count = len(pdf.pages) if max_pages is None else min(len(pdf.pages), max_pages)
            indices = range(count)
        else:
            indices = (page_index,)
        for i in indices:
            page = pdf.pages[i]
            try:
                check_resources(page.obj.get("/Resources"), set())
            except Exception as exc:
                logging.debug("could not read fonts on page %d of %s",
                              i + 1, path, exc_info=True)
                raise RuntimeError(tr(
                    "Schriften auf Seite {p0} konnten nicht geprüft werden.")
                    .format(p0=i + 1)) from exc
    return sorted(missing)


def low_resolution_images(path, min_dpi=300):
    """[(page, effective dpi)] for images placed below `min_dpi`.

    Effective resolution is pixels divided by the size the image is *placed*
    at, not by anything in the image itself: the same 500-pixel logo is 250 dpi
    across two inches and 50 dpi across ten. That placement lives in the
    content stream's transformation matrix, so this walks the stream and tracks
    the CTM through q/Q/cm to find how big each Do actually draws.

    A one-percent tolerance, because an image prepared at exactly the target
    lands a hair under it: a 2480-pixel image on A4 measures 299.96 dpi, and a
    report that flags every correctly-prepared file is a report nobody reads.
    """
    import pikepdf
    limit = min_dpi * 0.99
    findings = []
    with pikepdf.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            if i >= MAX_PAGES:
                break
            xobjects = (page.obj.get("/Resources") or {}).get("/XObject") or {}
            try:
                worst, _best = _page_image_dpi(page, xobjects)
            except Exception as exc:
                # Skipping the page would make the report claim success for
                # artwork that was never inspected.
                logging.debug("could not measure image resolution on page %d "
                              "of %s", i + 1, path, exc_info=True)
                raise RuntimeError(tr(
                    "Bildauflösung auf Seite {p0} konnte nicht geprüft werden.")
                    .format(p0=i + 1)) from exc
            if worst is not None and worst < limit:
                findings.append((i + 1, int(round(worst))))
    return findings


def highest_image_dpi(path, stop_above=None):
    """The finest image resolution anywhere in `path`, or None if it has none.

    The mirror of low_resolution_images, and asked for the opposite reason:
    that one answers "is there enough detail for the press", this one answers
    "is there more detail than the export was told to keep" — which is how an
    already-conformant file is told apart from one that still needs
    downsampling.

    Unlike the bounded preflight report, this scans every page: its caller
    can skip a conversion based on the answer. `stop_above` returns as soon
    as something exceeds it. Answering this means
    tracking the placement of every image, which means tokenising every
    content stream — 7 s on a four-page A0 poster carrying 94 MB of them. When
    the caller only wants to know *whether* anything is too fine, the first
    one that is settles it.
    """
    import pikepdf
    best = None
    with pikepdf.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            xobjects = (page.obj.get("/Resources") or {}).get("/XObject") or {}
            # This answer can skip PDF/X conversion. A failed or partial scan
            # must not be mistaken for proof that no image needs downsampling.
            _worst, page_best = _page_image_dpi(page, xobjects)
            if page_best is not None:
                best = page_best if best is None else max(best, page_best)
                if stop_above is not None and best > stop_above:
                    return best
    return best


def _page_image_dpi(page, xobjects):
    """(lowest, highest) effective dpi of the images `page` draws, or (None, None).

    Effective resolution is pixels divided by the size the image is *placed*
    at, so this walks the content stream tracking the CTM through q/Q/cm."""
    import pikepdf
    # A PDF unit is 1/72 inch, so an image drawn across `w` units at `px`
    # pixels wide is px / (w / 72) dpi.
    worst = best = None
    def multiply(left, right):
        a, b, c, d, e, f = left
        m = right
        return (a * m[0] + b * m[2], a * m[1] + b * m[3],
                c * m[0] + d * m[2], c * m[1] + d * m[3],
                e * m[0] + f * m[2] + m[4], e * m[1] + f * m[3] + m[5])

    def walk(stream, objects, initial, ancestors, resources):
        nonlocal worst, best
        # A tiling pattern has its own drawing stream and placement matrix.
        # Until that geometry is measured, its images cannot be certified by
        # scanning only the page and Form XObjects.
        if resources is not None:
            for pattern in (resources.get("/Pattern") or {}).values():
                if int(pattern.get("/PatternType", 0)) == 1:
                    raise ValueError("image resolution in tiling patterns is not measured")
        ctm, stack = initial, []
        # Inline images have no XObject resource. QPDF only includes them in
        # a filtered parse when all three BI/ID/EI tokens are requested.
        for instruction in pikepdf.parse_content_stream(stream, "q Q cm Do BI ID EI"):
            op = str(instruction.operator)
            if op == "q":
                stack.append(ctm)
                continue
            if op == "Q":
                ctm = stack.pop() if stack else ctm
                continue
            if op == "cm":
                ctm = multiply(tuple(float(v) for v in instruction.operands), ctm)
                continue
            if op == "INLINE IMAGE":
                image_width, image_height = instruction.iimage.width, instruction.iimage.height
            else:
                obj = objects.get(str(instruction.operands[0]))
                if obj is None:
                    raise ValueError("unresolved PDF XObject")
                subtype = obj.get("/Subtype")
                if subtype == pikepdf.Name("/Form"):
                    key = obj.objgen
                    if key in ancestors or len(ancestors) >= 64:
                        raise ValueError("cyclic or excessively nested PDF form")
                    matrix = tuple(float(v) for v in obj.get("/Matrix", (1, 0, 0, 1, 0, 0)))
                    resources = obj.get("/Resources")
                    nested = (resources.get("/XObject") or {}) if resources is not None else objects
                    walk(obj, nested, multiply(matrix, ctm), ancestors | {key}, resources)
                    continue
                if subtype != pikepdf.Name("/Image"):
                    continue
                image_width, image_height = int(obj.Width), int(obj.Height)
            # The drawn width and height are the lengths of the unit square's
            # edges under the CTM, which is what "placed size" means for an
            # image however it is rotated or sheared.
            drawn_w = (ctm[0] ** 2 + ctm[1] ** 2) ** 0.5
            drawn_h = (ctm[2] ** 2 + ctm[3] ** 2) ** 0.5
            if (not math.isfinite(drawn_w) or not math.isfinite(drawn_h)
                    or image_width <= 0 or image_height <= 0):
                raise ValueError("invalid image placement or dimensions")
            if drawn_w <= 0.0 or drawn_h <= 0.0:
                continue
            # Page rotation turns both the image and its axes; it cannot alter
            # effective dpi, even when the image is not square.
            dpi = min(image_width / (drawn_w / 72.0),
                      image_height / (drawn_h / 72.0))
            worst = dpi if worst is None else min(worst, dpi)
            best = dpi if best is None else max(best, dpi)
    # /UserUnit scales every page-space coordinate before it becomes a
    # physical point. Ignoring it makes image resolution too high or low.
    unit = _page_user_unit(page)
    walk(page, xobjects, (unit, 0.0, 0.0, unit, 0.0, 0.0), set(),
         page.obj.get("/Resources"))
    return worst, best


def transparent_pages(path, *, max_pages=MAX_PAGES):
    """Pages that use live transparency.

    Worth knowing before an export, because these are the pages that cost
    something. PDF/X-3 is PDF 1.3, which has no transparency at all, so each
    of them is *flattened*: rendered to pixels and embedded as an image. Two
    consequences an operator should hear about beforehand rather than discover
    afterwards —

      * vector artwork on those pages stops being vector. Everywhere else it
        survives the export untouched and stays sharp at any size; here it
        becomes a raster at the configured resolution.
      * it is slow. Flattening an A0 page means rendering roughly a
        thousand megapixels, and that is where the minutes go.

    Detected from transparency groups, soft masks, alpha below 1 and
    non-normal blend modes in graphics states.
    """
    import pikepdf
    found = []

    def contains_transparency(obj, resources, seen, depth=0):
        if depth > 64:
            raise ValueError("resource nesting exceeds 64 levels")
        soft_mask = obj.get("/SMask")
        if soft_mask is not None and str(soft_mask) != "/None":
            return True
        group = obj.get("/Group")
        if group is not None and str(group.get("/S", "")) == "/Transparency":
            return True
        if resources is None:
            return False
        resource_id = getattr(resources, "objgen", (0, 0))
        if resource_id != (0, 0):
            if resource_id in seen:
                return False
            seen.add(resource_id)
        for state in (resources.get("/ExtGState") or {}).values():
            soft = state.get("/SMask")
            if soft is not None and str(soft) != "/None":
                return True
            blend = state.get("/BM")
            if blend is not None:
                modes = blend if isinstance(blend, pikepdf.Array) else (blend,)
                if any(str(mode) not in ("/Normal", "/Compatible") for mode in modes):
                    return True
            if (float(state.get("/ca", 1)) < 1.0
                    or float(state.get("/CA", 1)) < 1.0):
                return True
        nested_objects = list((resources.get("/XObject") or {}).values())
        nested_objects += list((resources.get("/Pattern") or {}).values())
        for nested in nested_objects:
            obj_id = getattr(nested, "objgen", (0, 0))
            if obj_id != (0, 0):
                if obj_id in seen:
                    continue
                seen.add(obj_id)
            if contains_transparency(nested, nested.get("/Resources"), seen, depth + 1):
                return True
        return False

    with pikepdf.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            if max_pages is not None and i >= max_pages:
                break
            try:
                if contains_transparency(page.obj, page.obj.get("/Resources"), set()):
                    found.append(i + 1)
            except Exception as exc:
                logging.debug("could not read transparency on page %d of %s",
                              i + 1, path, exc_info=True)
                raise RuntimeError(tr(
                    "Transparenz auf Seite {p0} konnte nicht geprüft werden.")
                    .format(p0=i + 1)) from exc
    return found


def layer_summary(path):
    """(layers visible by default, layers switched off by default).

    PDF/X has no optional content, so both lists get resolved away on export —
    the visible ones into the page, the others out of the file entirely.
    """
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject
    with PdfReader(path, strict=False) as reader:
        oc = reader.trailer["/Root"].get("/OCProperties")
        if not oc:
            return [], []
        oc = oc.get_object()
        default = oc.get("/D")
        on_ids, off_ids = set(), set()
        base_state = "/ON"
        if default is not None:
            default = default.get_object()
            base_state = str(default.get("/BaseState", "/ON"))
            for key, target in (("/ON", on_ids), ("/OFF", off_ids)):
                for ref in default.get(key, ArrayObject()):
                    target.add((ref.idnum, ref.generation))
        if base_state not in ("/ON", "/OFF") or on_ids & off_ids:
            raise ValueError(tr("Die Standardsichtbarkeit der Ebenen ist nicht eindeutig."))
        on, off = [], []
        for ref in oc.get("/OCGs", ArrayObject()):
            name = str(ref.get_object().get("/Name", tr("(unbenannt)")))
            ident = (ref.idnum, ref.generation)
            visible = ident in on_ids or (ident not in off_ids and base_state == "/ON")
            (on if visible else off).append(name)
        return on, off
