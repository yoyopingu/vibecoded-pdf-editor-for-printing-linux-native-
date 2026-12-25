"""The page a viewer shows, as opposed to the full sheet stored in the file.

Acrobat's crop, and any other edit that only sets a CropBox, leaves the old
drawing in the content stream and hides it. /Rotate turns the page for
display without moving that drawing. Tools that measure the raw MediaBox, or
that resize the page without clipping, therefore act on the hidden original.

Both pikepdf pages (``.obj``) and pypdf pages (the page is the dictionary)
are accepted. The rectangle is the CropBox clipped to the MediaBox, which is
what the PDF spec says a viewer displays, and what pdfium reports.
"""
import os
import threading
from contextlib import closing


_content_sources = {}
# Cropped pages may be copied to another tab or retained by undo history. Keep
# their private sources for the process lifetime, then remove them together.
_crop_sources = None
_crop_sources_lock = threading.Lock()


def _file_revision(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    # A same-size rewrite can restore mtime, but cannot preserve ctime. Using
    # the stale original would attach edited artwork to changed page metadata.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns)


def _content_source(path):
    record = _content_sources.get(path)
    if (record is not None and _file_revision(record[0]) == record[2]
            and _file_revision(path) == record[3]):
        return record[:2]
    return None


def register_content_source(path, original, index):
    """Associate a one-page content edit with its page in the original file."""
    original, index = _content_source(original) or (original, index)
    revision = _file_revision(original)
    edited_revision = _file_revision(path)
    if revision is not None and edited_revision is not None:
        _content_sources[path] = (original, index, revision, edited_revision)


MM_TO_PT = 2.8346456693


def _page_node(page):
    """The page dictionary. pikepdf keeps it on ``.obj``; a pypdf page is it."""
    node = getattr(page, "obj", None)
    return page if node is None else node


def _inherited_rotate(page) -> int:
    """/Rotate, following the page tree. It may live on a /Pages node."""
    node = _page_node(page)
    for _ in range(32):
        try:
            if "/Rotate" in node:
                return int(node["/Rotate"]) % 360
            node = node["/Parent"]
        except Exception:
            break
    return 0


def _box_rect(obj):
    v = [float(x) for x in obj]
    return (min(v[0], v[2]), min(v[1], v[3]), max(v[0], v[2]), max(v[1], v[3]))


def _visible_box(page):
    """The rectangle a viewer shows: CropBox clipped to the MediaBox.

    The spec requires that intersection. A missing CropBox, or one that does
    not overlap the MediaBox, means the MediaBox itself — a stale box left
    larger than the page must not become the layout.
    """
    x0, y0, x1, y1 = _box_rect(page.mediabox)
    try:
        cx0, cy0, cx1, cy1 = _box_rect(page.cropbox)
    except Exception:
        return x0, y0, x1, y1
    ix0, iy0 = max(x0, cx0), max(y0, cy0)
    ix1, iy1 = min(x1, cx1), min(y1, cy1)
    # Even a sub-point CropBox is a valid visible region; treating it as
    # missing exposes the content the author deliberately cropped away.
    if ix1 > ix0 and iy1 > iy0:
        return ix0, iy0, ix1, iy1
    return x0, y0, x1, y1


def is_quarter_turned(rotation) -> bool:
    """True when the turn swaps the page's width and height.

    A page turned by 90 or 270 degrees is a portrait sheet on a landscape
    page and the other way round. The test is written out instead of
    ``rotation % 180`` because a turn of 180 keeps the shape, and mixing the
    two up is how a landscape sheet ended up on a portrait one.
    """
    return int(rotation or 0) % 180 == 90


def displayed_size(page, extra_rot=0):
    """(width, height) as displayed, including a page-manager rotation on top
    of the file's own /Rotate. ``extra_rot`` is degrees, clockwise in the PDF
    sense, the same numbers /Rotate uses."""
    x0, y0, x1, y1 = _visible_box(page)
    w, h = x1 - x0, y1 - y0
    rot = (_inherited_rotate(page) + int(extra_rot or 0)) % 360
    if is_quarter_turned(rot):
        w, h = h, w
    return w, h


def _visible_size(page):
    """(width, height) of the page as it is displayed.

    The visible box with /Rotate applied. This is what pdfium reports, and
    therefore what a preview draws, so layout maths must use it too.
    """
    return displayed_size(page, 0)


def _mat_mul(m, n):
    """Compose two PDF matrices (a b c d e f): apply `m` first, then `n`."""
    a1, b1, c1, d1, e1, f1 = m
    a2, b2, c2, d2, e2, f2 = n
    return (a1 * a2 + b1 * c2, a1 * b2 + b1 * d2,
            c1 * a2 + d1 * c2, c1 * b2 + d1 * d2,
            e1 * a2 + f1 * c2 + e2, e1 * b2 + f1 * d2 + f2)


def _mat_inv(m):
    """Inverse of a PDF matrix. Raises ValueError if it cannot be inverted."""
    a, b, c, d, e, f = m
    det = a * d - b * c
    if abs(det) < 1e-12:
        raise ValueError("singular page matrix")
    return (d / det, -b / det, -c / det, a / det,
            (c * f - d * e) / det, (b * e - a * f) / det)


def _display_matrix(box, rot):
    """Matrix mapping a page's visible box into display space.

    Origin at (0, 0) and /Rotate applied: the coordinate system a viewer
    shows. A tool can then do its geometry there instead of in raw MediaBox
    coordinates, and map back with the inverse when it has to draw into the
    file.
    """
    x0, y0, x1, y1 = box
    rot = rot % 360
    if rot == 90:
        return (0.0, -1.0, 1.0, 0.0, -y0, x1)
    if rot == 180:
        return (-1.0, 0.0, 0.0, -1.0, x1, y1)
    if rot == 270:
        return (0.0, 1.0, -1.0, 0.0, y1, -x0)
    return (1.0, 0.0, 0.0, 1.0, -x0, -y0)


def transform_rect(rect, matrix):
    """Bounds of a rectangle after a PDF affine transform."""
    x0, y0, x1, y1 = rect
    a, b, c, d, e, f = matrix
    points = [(a*x + c*y + e, b*x + d*y + f)
              for x, y in ((x0, y0), (x0, y1), (x1, y0), (x1, y1))]
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


PAGE_BOX_NAMES = ("MediaBox", "CropBox", "BleedBox", "TrimBox", "ArtBox")


def read_display_boxes(path, index, extra_rotation=0):
    """Read declared boxes in visible page coordinates without rendering."""
    import pikepdf
    with pikepdf.open(path) as pdf:
        page = pdf.pages[index]
        visible = _visible_box(page)
        matrix = _display_matrix(visible, _inherited_rotate(page) + extra_rotation)
        boxes = {"MediaBox": _box_rect(page.mediabox), "CropBox": visible}
        for name in PAGE_BOX_NAMES[2:]:
            value = page.obj.get("/" + name)
            try:
                if value is not None and len(value) == 4:
                    boxes[name] = _box_rect(value)
            except (TypeError, ValueError):
                continue
        x0, y0, x1, y1 = transform_rect(visible, matrix)
        return x1 - x0, y1 - y0, {
            name: transform_rect(rect, matrix) for name, rect in boxes.items()}


def add_turned_page(writer, page, rotation):
    """Add `page` to a pypdf writer, turned by `rotation` degrees clockwise.

    The turn goes onto the writer's copy, never onto the reader's page.
    pypdf's rotate() *adds* to the /Rotate it finds, and a reader hands out the
    same page object for every copy of a source page — so turning the reader's
    page for the second copy of a page turned it once more than the first, and
    the document's second page came out a further 90 degrees round than its
    first. add_page clones the page, so every written page keeps its own
    /Rotate.

    `rotation` is the page manager's turn. The file's own /Rotate is kept and
    turned with it, which is what the viewer shows (see displayed_size).
    """
    added = writer.add_page(page)
    if rotation:
        added.rotate(rotation)
    return added


def _page_form_names(page, seen_trees=None):
    """Find names in field trees cloned through this page's widgets.

    Cloning a widget also clones its parent and siblings, even when those
    siblings are on unselected pages. Parent names are catalog entries too.
    """
    for reference in page.get('/Annots', ()):
        node = reference.get_object()
        if node.get('/Subtype') != '/Widget':
            continue
        widget_id = id(node)
        visited = set()
        while True:
            node = node.get_object()
            identity = id(node)
            if identity in visited:
                from tools.i18n import tr
                raise ValueError(tr('Die Formularstruktur konnte nicht sicher gelesen werden.'))
            visited.add(identity)
            parent = node.get('/Parent')
            if parent is None:
                break
            node = parent

        # A form can have thousands of widgets under one root. The same tree
        # only needs to be inspected once while its source reader stays open.
        if seen_trees is not None:
            if id(node) in seen_trees:
                if widget_id not in seen_trees[id(node)]:
                    from tools.i18n import tr
                    raise ValueError(tr('Die Formularstruktur konnte nicht sicher gelesen werden.'))
                continue

        # Walk the whole reachable tree: cloning /Kids can bring fields from
        # other pages along with the selected widget.
        stack = [(node, '', '')]
        visited = set()
        while stack:
            field, qualified, mapped = stack.pop()
            field = field.get_object()
            identity = id(field)
            if identity in visited:
                continue
            visited.add(identity)
            if '/T' in field:
                part = str(field['/T'])
                qualified = '.'.join(filter(None, (qualified, part)))
                mapped = '.'.join(filter(None, (mapped, part)))
                yield qualified
            if '/TM' in field:
                mapped = str(field['/TM'])
            if mapped and mapped != qualified:
                yield mapped
            stack.extend((child, qualified, mapped) for child in field.get('/Kids', ()))
        if widget_id not in visited:
            from tools.i18n import tr
            raise ValueError(tr('Die Formularstruktur konnte nicht sicher gelesen werden.'))
        if seen_trees is not None:
            seen_trees[id(node)] = visited


def check_form_field_collisions(page, path, owners, seen_trees=None):
    """Reject form names already reached from a different source document."""
    original = _content_source(path)
    owner = os.path.realpath(original[0] if original else path)
    for name in _page_form_names(page, seen_trees):
        previous = owners.setdefault(name, owner)
        if previous != owner:
            from tools.i18n import tr
            raise ValueError(tr(
                'Formularfeld „{p0}“ kommt in mehreren Dateien vor. '
                'Bitte vor dem Zusammenführen umbenennen oder reduzieren.'
            ).format(p0=name))


def write_view_pages(writer, sources, rotations=None, check=None, *, require_all=True):
    """Write the pages a page manager shows into `writer`.

    `sources` is a list of (path, page_index) in display order, `rotations` a
    parallel list of the page manager's turns in degrees (0 for none). The
    written pages are returned, in the same order.

    Why not add_page: it drops the catalog's /AcroForm, so a document with a
    form lost every field as soon as the page manager had been edited — the
    flattened view and Ctrl+S both wrote a file the Formulare tool could no
    longer read. append keeps the form.

    Why one append per file and not one per page: each append call copies the
    reader's resources again unless the translation table survives it, so the
    pages of one file go in with a single call. The output stays the size it
    was, and every written page keeps its own /Rotate — a page the page
    manager copied is a second entry for the same source page, and each copy
    has to be turned on its own (see add_turned_page).
    """
    from pypdf import PdfReader
    from pypdf.generic import NameObject
    if rotations is None:
        rotations = [0] * len(sources)
    if len(rotations) != len(sources):
        raise ValueError("rotations must have one entry per source")
    readers = {}
    written = []
    runs = []
    for (path, index), rot in zip(sources, rotations):
        edited = _content_source(path) if index == 0 else None
        # An edited page's standalone copy supplies its render. When writing
        # the document, append its original page in the same run as its peers
        # so pypdf can translate internal links and retain form relationships.
        original, page_index = edited or (path, index)
        item = (page_index, rot, path if edited else None)
        if runs and runs[-1][0] == original:
            runs[-1][1].append(item)
        else:
            runs.append((original, [item]))

    def reader_for(path):
        # A symlink or relative spelling of the same source must reuse the
        # same translation table, including its shared form fields.
        path = os.path.realpath(path)
        reader = readers.get(path)
        if reader is None:
            reader = readers[path] = PdfReader(path, strict=False)
            # Keep the translations for the reader across subsequent runs.
            writer.reset_translation(reader)
        return reader

    try:
        # Separate source documents can use the same field name for different
        # values. pypdf retains both widgets but exposes only one field in the
        # merged catalog. Check trees reached by selected widgets before
        # modifying the writer; unrelated field trees must not block a subset.
        owners = {}
        seen_trees = {}
        for path, items in runs:
            if check is not None:
                check()
            reader = reader_for(path)
            for index in {item[0] for item in items}:
                if not 0 <= index < len(reader.pages):
                    if require_all:
                        from tools.i18n import tr
                        raise ValueError(tr('Eine oder mehrere Seiten konnten nicht gelesen werden.'))
                    continue
                check_form_field_collisions(reader.pages[index], path, owners, seen_trees)
        for path, items in runs:
            if check is not None:
                check()
            reader = reader_for(path)
            # Some callers deliberately handle a shortened result themselves.
            # Save, snapshots and page moves must instead fail before publishing:
            # a stale index can otherwise silently discard a customer's page.
            if require_all and any(not 0 <= item[0] < len(reader.pages) for item in items):
                from tools.i18n import tr
                raise ValueError(tr('Eine oder mehrere Seiten konnten nicht gelesen werden.'))
            items = [item for item in items if 0 <= item[0] < len(reader.pages)]
            if not items:
                continue
            before = len(writer.pages)
            # Do not clone a replaced stream at all. Reassigning /Contents
            # afterwards still leaves the unused original data in the writer.
            content_keys = ("/Contents", "/Resources") if any(item[2] for item in items) else ()
            writer.append(reader, pages=[i for i, _, _ in items],
                          import_outline=False, excluded_fields=content_keys)
            for offset, (index, rot, content) in enumerate(items):
                page = writer.pages[before + offset]
                if content_keys:
                    replacement = reader_for(content).pages[0] if content else reader.pages[index]
                    for key in content_keys:
                        if key in replacement:
                            page[NameObject(key)] = replacement.raw_get(key).clone(writer)
                if rot:
                    page.rotate(rot)
                written.append(page)
    finally:
        for reader in readers.values():
            try:
                reader.close()
            except Exception:
                pass       # a reader that cannot be closed is not a failure
    return written


def _crop_hides_content(page) -> bool:
    """True when the visible page is smaller than the MediaBox.

    A rotation alone does not count: viewers already honour /Rotate, and
    rewriting those pages would only change the file, not the picture.
    """
    mx0, my0, mx1, my1 = _box_rect(page.mediabox)
    x0, y0, x1, y1 = _visible_box(page)
    # Small crops can still hide artwork; rounding them away before OCR
    # would bring that artwork back into the rasterised page.
    return x0 > mx0 or y0 > my0 or x1 < mx1 or y1 < my1


def apply_visible_transform(page, pdf, matrix, clip, width, height):
    """Draw only `clip`, through `matrix`, on a new upright page.

    The clip rectangle is in the content's own user space and inside the same
    q/Q as the matrix, so it travels with the drawing. Content Acrobat hid
    outside the CropBox is dropped instead of sliding back onto the new page.
    /Rotate is cleared because the matrix already applied it.
    """
    import pikepdf
    contents = page.get("/Contents")
    if contents is not None:
        if isinstance(contents, pikepdf.Array):
            old = b" ".join(bytes(s.read_bytes()) for s in contents)
        else:
            old = bytes(contents.read_bytes())
        x0, y0, x1, y1 = clip
        a, b, c, d, e, f = matrix
        hdr = (f"q\n{a:.6f} {b:.6f} {c:.6f} {d:.6f} {e:.4f} {f:.4f} cm\n"
               f"{x0:.4f} {y0:.4f} {x1 - x0:.4f} {y1 - y0:.4f} re W n\n").encode()
        page["/Contents"] = pikepdf.Stream(pdf, hdr + old + b"\nQ")
    box = pikepdf.Array([pikepdf.Real(0), pikepdf.Real(0),
                         pikepdf.Real(float(width)), pikepdf.Real(float(height))])
    page.mediabox = box
    page.obj["/CropBox"] = box
    page.obj["/Rotate"] = 0
    for key in ("/TrimBox", "/BleedBox", "/ArtBox"):
        if key in page.obj:
            del page.obj[key]


def crop_page_file(src_path, index, extra_rotation, fractions):
    """Write a one-page temporary PDF with its CropBox cut to a displayed rect.

    ``fractions`` is (x0, y0, x1, y1) in displayed page coordinates, measured
    from the top-left like the viewer's rectangle. Returns the temp file path.
    """
    import tempfile
    from pypdf import PdfWriter
    from pypdf.generic import RectangleObject
    from tools.i18n import tr

    fx0, fy0, fx1, fy1 = fractions
    with closing(PdfWriter()) as out:
        # This one-page source may later be saved through the page manager.
        # Keep its AcroForm linked so both the temporary view and that save
        # retain the cropped page's interactive fields.
        pages = write_view_pages(out, [(src_path, index)])
        if not pages:
            raise IndexError(index)
        page = pages[0]
        visible = _visible_box(page)
        rot = (_inherited_rotate(page) + int(extra_rotation or 0)) % 360
        matrix = _display_matrix(visible, rot)
        pw, ph = displayed_size(page, extra_rotation)
        x0, x1 = min(fx0, fx1) * pw, max(fx0, fx1) * pw
        y0, y1 = (1 - max(fy0, fy1)) * ph, (1 - min(fy0, fy1)) * ph
        raw = transform_rect((x0, y0, x1, y1), _mat_inv(matrix))
        cx0, cy0, cx1, cy1 = visible
        raw = (max(cx0, raw[0]), max(cy0, raw[1]),
               min(cx1, raw[2]), min(cy1, raw[3]))
        if raw[2] - raw[0] <= 1 or raw[3] - raw[1] <= 1:
            raise ValueError(tr("Der Ausschnitt ist zu klein."))
        page.cropbox = RectangleObject(raw)
        global _crop_sources
        with _crop_sources_lock:      # two tabs can be cropping at once
            if _crop_sources is None:
                _crop_sources = tempfile.TemporaryDirectory(prefix="folio_quickcrop_")
        fd, dest = tempfile.mkstemp(prefix="page_", suffix=".pdf", dir=_crop_sources.name)
        try:
            with os.fdopen(fd, "wb") as file:
                out.write(file)
        except Exception:
            os.unlink(dest)
            raise
    return dest


def materialize_visible(src, dest) -> bool:
    """Rewrite `src` to `dest` so each cropped page is only its visible page.

    Returns False, and writes nothing, when no page hides anything — the
    caller keeps using `src`. Rotation alone is left as /Rotate, which every
    viewer already applies.
    """
    import pikepdf
    with pikepdf.open(src) as pdf:
        changed = False
        for page in pdf.pages:
            if not _crop_hides_content(page):
                continue
            annots = page.obj.get("/Annots")
            if annots is not None and (not isinstance(annots, pikepdf.Array) or len(annots)):
                # The transform below moves the content stream but does not
                # transform widget, link or annotation geometry. Refuse rather
                # than pass a visibly misaligned page to OCR.
                from tools.i18n import tr
                raise ValueError(tr(
                    "Eine zugeschnittene Seite enthält Anmerkungen oder "
                    "Formularfelder. Bitte diese vor der OCR reduzieren oder entfernen."))
            changed = True
            box = _visible_box(page)
            apply_visible_transform(
                page, pdf, _display_matrix(box, _inherited_rotate(page)),
                box, *_visible_size(page))
        if not changed:
            return False
        pdf.save(dest)
    return True
