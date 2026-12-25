"""N-Up ordering, placement and vector output shared with the print dialog."""
import math
import os
import tempfile
from dataclasses import dataclass

import pikepdf

from tools.i18n import tr
from tools.pagebox import _display_matrix, _mat_mul, _visible_size, transform_rect
from tools.panels._cropmarks import (DEFAULT_TRIM_MARK_PATTERN, _crop_mark_segments,
                                   _crop_mark_stream, _mark_clear, _trim_mark_segments)
from tools.panels._imposition import (_slot_placement, _flatten_annots,
                                      form_factory, full_scale_problem,
                                      require_source_page)
from tools.panels._press_boxes import PagePreparation, _intersection, declared_piece_boxes
from tools.render.document_cache import _stat_key


def _nup_sheet_count(n_pages, n_slot, mode):
    if mode == 1:
        return n_pages
    if mode == 3:
        return 2 * math.ceil(n_pages / (2 * n_slot))
    return math.ceil(n_pages / n_slot)


def _nup_sheet_pages(n_pages, n_slot, mode, sheet, cols=None):
    """Share source ordering between preview and export.

    Cut-and-stack deals consecutive runs into separate piles, in reading order
    across the grid. Padding belongs at the end of those runs, not at the end
    of a sequential sheet list, or cutting an uneven job scrambles its order.
    Double-sided mode pairs consecutive source pages on each physical piece;
    its back slots mirror each row for long-edge duplex on portrait stock.
    Repeat mode fills every slot; sequential mode leaves unused slots blank.
    """
    if mode == 1:
        return [sheet] * n_slot
    sheets = _nup_sheet_count(n_pages, n_slot, mode)
    if mode == 3:
        physical_sheets = sheets // 2
        side = sheet % 2
        physical_sheet = sheet // 2
        cols = cols or n_slot
        if n_slot % cols:
            cols = n_slot
        pages = []
        for slot in range(n_slot):
            pile = slot
            if side:
                row, col = divmod(slot, cols)
                pile = row * cols + cols - 1 - col
            page = 2 * (pile * physical_sheets + physical_sheet) + side
            pages.append(page if page < n_pages else None)
        return pages
    pages = [(slot * sheets + sheet if mode == 2 else sheet * n_slot + slot)
             for slot in range(n_slot)]
    return [page if page < n_pages else None for page in pages]


def _nup_sheet_of(position, n_pages, n_slot, mode):
    """The first sheet side _nup_sheet_pages() puts this page on."""
    if mode == 0:
        return position // n_slot
    if mode == 1:
        return position
    sheets = _nup_sheet_count(n_pages, n_slot, mode)
    if mode == 3:
        return 2 * (position // 2 % (sheets // 2)) + position % 2
    return position % sheets


def _nup_slot_rects(params, n_slot):
    """The (x0, y0, x1, y1) rectangle (PDF points, origin bottom-left) of every
    slot on a sheet. Pages fit inside these cells; crop marks follow the
    actual placed page rectangles instead of the cells' blank padding."""
    (out_w, out_h, mt, mb, ml, mr, gh, gv, slot_w, slot_h, cols, rows) = params
    rects = []
    for slot_i in range(n_slot):
        col_i = slot_i % cols; row_i = slot_i // cols
        x0 = ml + col_i * (slot_w + gh)
        y0 = out_h - mt - (row_i + 1) * slot_h - row_i * gv
        rects.append((x0, y0, x0 + slot_w, y0 + slot_h))
    return rects


def _nup_page_rect(width, height, slot, fixed_scale=None, mode="fit"):
    """Placed page edges, using the same fit/centering as the PDF transform."""
    x0, y0, x1, y1 = slot
    if mode == "stretch":
        return slot
    if mode == "cut":
        fixed_scale = max((x1 - x0) / width, (y1 - y0) / height)
    scale, x, y = _slot_placement((0.0, 0.0, width, height), 0, slot,
                                fixed_scale=fixed_scale)
    return x, y, x + width * scale, y + height * scale


def _full_scale_problem(max_w, max_h, params):
    """Why pages of `max_w` x `max_h` points will not fit their slots at 100 %,
    or None if they fit.

    The rule and the sentence live in tools/panels/_imposition.py, with the
    placement maths both tools share. What is specific here is the sheet that
    would work: the same arithmetic "Wie Quellseite x Raster" uses, so the size
    the message names is one this tool can actually produce."""
    (out_w, out_h, mt, mb, ml, mr, gh, gv, slot_w, slot_h, cols, rows) = params
    return full_scale_problem(
        max_w, max_h, slot_w, slot_h,
        need_w=max_w * cols + ml + mr + gh * (cols - 1),
        need_h=max_h * rows + mt + mb + gv * (rows - 1))


@dataclass(frozen=True)
class NUpPage:
    size: tuple
    artwork: tuple
    clip: tuple
    bleed: tuple
    trim: tuple


@dataclass(frozen=True)
class PlacedPiece:
    page: tuple
    artwork: tuple
    clip: tuple
    bleed: tuple
    trim: tuple


@dataclass(frozen=True)
class NUpLayout:
    params: tuple
    sheet_marks: tuple
    mode: str
    page_marks: bool
    mark_pattern: str

    @property
    def slots(self):
        cols, rows = self.params[-2:]
        return _nup_slot_rects(self.params, cols * rows)

    @property
    def grid_box(self):
        width, height, top, bottom, left, right = self.params[:6]
        return left, bottom, width - right, height - top

    def page_rect(self, size, slot):
        if self.mode == "actual":
            problem = _full_scale_problem(*size, self.params)
            if problem:
                raise ValueError(problem)
        return _nup_page_rect(*size, slot, 1.0 if self.mode == "actual" else None,
                              self.mode)

    def place(self, page, slot):
        pw, ph = page.size
        x0, y0, x1, y1 = self.page_rect(page.size, slot)
        matrix = ((x1 - x0) / pw, 0, 0, (y1 - y0) / ph, x0, y0)
        return PlacedPiece(
            _intersection((x0, y0, x1, y1), slot),
            _mat_mul(page.artwork, matrix),
            _intersection(transform_rect(page.clip, matrix), slot),
            _intersection(transform_rect(page.bleed, matrix), slot),
            _intersection(transform_rect(page.trim, matrix), slot))

    def marks(self, pieces):
        if not self.page_marks:
            return self.sheet_marks
        # A tight gutter may leave no room for a tick. Never draw a piece
        # mark over neighbouring artwork or outside the physical sheet.
        width, height = self.params[:2]
        stock = (0, 0, width, height)
        marks = []
        for i, piece in enumerate(pieces):
            if piece.trim is None or piece.bleed is None:
                continue
            others = [other.clip for j, other in enumerate(pieces)
                      if i != j and other.clip is not None]
            segments = _trim_mark_segments(piece.trim, piece.bleed, stock,
                                           self.mark_pattern, strict=False, obstacles=others)
            for segment in segments:
                if _mark_clear(segment, stock, others):
                    marks.append(segment)
        return (*self.sheet_marks, *marks)


@dataclass(frozen=True)
class NUpSettings:
    cols: int
    rows: int
    order: int
    margins: tuple
    gaps: tuple
    stock_size: tuple
    mode: str
    page_marks: bool
    sheet_marks: bool
    preparation: PagePreparation = None
    mark_pattern: str = DEFAULT_TRIM_MARK_PATTERN

    @property
    def cells(self):
        return self.cols * self.rows

    def sheet_size(self, source_width, source_height):
        if self.stock_size is not None:
            return self.stock_size
        top, bottom, left, right = self.margins
        gh, gv = self.gaps
        auto_w = source_width * self.cols + left + right + gh * (self.cols - 1)
        auto_h = source_height * self.rows + top + bottom + gv * (self.rows - 1)
        return auto_w, auto_h

    @property
    def needs_declared_boxes(self):
        if self.preparation is not None:
            return self.preparation.needs_declared_boxes
        return self.page_marks

    def source_page(self, width, height, declared=None):
        if self.preparation is not None:
            size, _, (bleed, trim, artwork, _) = self.preparation.geometry(
                width, height, declared)
            return NUpPage(size, artwork, bleed, bleed, trim)
        visible = (0, 0, width, height)
        bleed, trim = declared or (visible, visible)
        return NUpPage((width, height), (1, 0, 0, 1, 0, 0), visible, bleed, trim)

    def pdf_source_page(self, page):
        declared = (declared_piece_boxes(page)
                    if self.needs_declared_boxes else None)
        return self.source_page(*_visible_size(page), declared=declared)

    def layout(self, width, height):
        mt, mb, ml, mr = self.margins
        gh, gv = self.gaps
        slot_w = (width - ml - mr - gh * (self.cols - 1)) / self.cols
        slot_h = (height - mt - mb - gv * (self.rows - 1)) / self.rows
        if slot_w <= 1 or slot_h <= 1:
            raise ValueError(tr("Abstände zu groß — kein Platz für Inhalt."))
        params = (width, height, mt, mb, ml, mr, gh, gv,
                  slot_w, slot_h, self.cols, self.rows)
        marks = ()
        if self.sheet_marks:
            # The grid footprint is the sheet's finished area. Stock margins
            # provide the slug; individual pieces have their own trim and bleed.
            grid = (ml, mb, width - mr, height - mt)
            marks = _trim_mark_segments(grid, grid, (0, 0, width, height), self.mark_pattern)
        return NUpLayout(params, tuple(marks), self.mode, self.page_marks, self.mark_pattern)


def write_nup(src, out, pages, representative, settings, report):
    """Measure and validate the captured view before replacing any output."""
    report.check()
    revision = _stat_key(src)
    if revision is None:
        raise ValueError(tr("Eine Quelldatei wurde während der Vorbereitung geändert."))
    with pikepdf.open(src) as pdf:
        pages = list(pages)
        if not pages:
            raise ValueError(tr("Keine Seiten ausgewaehlt."))
        for index in pages:
            require_source_page(index, len(pdf.pages))
        representative = representative if representative in pages else pages[0]
        sources = {}
        max_w = max_h = 0.0
        for index in dict.fromkeys(pages):
            report.check()
            source = sources[index] = settings.pdf_source_page(pdf.pages[index])
            w, h = source.size
            max_w, max_h = max(w, max_w), max(h, max_h)
        layout = settings.layout(*settings.sheet_size(*sources[representative].size))
        if settings.mode == "actual":
            problem = _full_scale_problem(max_w, max_h, layout.params)
            if problem:
                raise ValueError(problem)
    cells = settings.cells
    positions = [pages[i] if i is not None else None
                 for sheet in range(_nup_sheet_count(len(pages), cells, settings.order))
                 for i in _nup_sheet_pages(len(pages), cells, settings.order, sheet,
                                           settings.cols)]
    with tempfile.TemporaryDirectory(prefix=".folio-nup-",
                                     dir=os.path.dirname(os.path.abspath(out))) as temp:
        staged = os.path.join(temp, "layout.pdf")
        _, summary = _build_nup(src, staged, positions, layout.params, cells, report,
                                layout=layout, sources=sources)
        report.check()
        # Measurement and imposition open the file separately. A replacement
        # between them could apply one document's boxes to another's artwork.
        if _stat_key(src) != revision:
            raise ValueError(tr("Eine Quelldatei wurde während der Vorbereitung geändert."))
        os.replace(staged, out)
    return out, summary


def _build_nup(src, out, src_pages, params, n_slot, report, crop_marks=False,
               fixed_scale=None, border=False, layout=None, sources=None,
               sheet_progress=None):
    """Build the N-Up PDF on a worker thread (via BasePanel.run_async).

    Each source page becomes a Form XObject that is scaled to fit its slot,
    keeping its aspect ratio, and centred there — or, with `fixed_scale=1.0`,
    placed at its own size and centred without being resized at all. `border`
    strokes a hairline around each occupied slot (the print dialog's
    Seitenrahmen). Faster than pypdf's ``merge_transformed_page`` on
    vector-heavy pages (which parses + decompresses every content stream —
    ~30s and a 10× larger output for a dense 4-page file vs ~0.5s here) and
    keeps the source content compressed. Only plain data crosses the thread
    boundary."""
    with pikepdf.open(src) as src_doc, pikepdf.new() as out_doc:
        summary = _write_nup_sheets(src_doc, out_doc, src_pages, params, n_slot, report,
                                    crop_marks, fixed_scale, border, layout, sources,
                                    sheet_progress)
        report(tr("Schreibe Datei …"))
        report.check()
        out_doc.save(out)
    return out, summary


def _write_nup_sheets(src_doc, out_doc, src_pages, params, n_slot, report,
                      crop_marks, fixed_scale, border, layout, sources,
                      sheet_progress=None):
    (out_w, out_h, mt, mb, ml, mr, gh, gv, slot_w, slot_h, cols, rows) = params
    report.check()
    _flatten_annots(src_doc)
    rects = _nup_slot_rects(params, n_slot)

    # One Form XObject per used source page, built once and reused across
    # slots and sheets — see form_factory's docstring for what it pins down.
    _form_for = form_factory(src_doc)

    # Marks depend on each occupied page, not the grid: fitting can leave
    # padding inside a cell, and mixed-size sheets have different trim edges.
    n_sheets = math.ceil(len(src_pages) / n_slot)
    placed   = 0
    for sheet_i in range(n_sheets):
        report.check()
        report(f"{tr('Blatt')} {sheet_i+1} / {n_sheets} …")
        if sheet_progress is not None:
            sheet_progress(sheet_i, n_sheets, 0)
        sheet = out_doc.add_blank_page(page_size=(out_w, out_h))
        if layout is not None:
            sheet.obj["/CropBox"] = sheet.mediabox
            if layout.sheet_marks:
                sheet.obj["/TrimBox"] = pikepdf.Array(layout.grid_box)
                sheet.obj["/BleedBox"] = sheet.obj["/TrimBox"]
        mark_rects = []
        pieces = []
        names = {}   # one resource name per page, even when it fills several slots
        for slot_i in range(n_slot):
            page_i = sheet_i * n_slot + slot_i
            if page_i >= len(src_pages): break
            src_pi = src_pages[page_i]
            if src_pi is None: continue
            require_source_page(src_pi, len(src_doc.pages))
            fx, box, rot = _form_for(src_pi)
            slot = rects[slot_i]
            clip = ""
            if layout is None:
                s, tx, ty = _slot_placement(box, rot, slot, fixed_scale=fixed_scale)
                matrix = (s, 0, 0, s, tx, ty)
                if crop_marks:
                    mark_rects.append(_nup_page_rect(*_visible_size(src_doc.pages[src_pi]),
                                                     slot, fixed_scale))
            else:
                piece = layout.place(sources[src_pi], slot)
                pieces.append(piece)
                if piece.clip is None:
                    placed += 1
                    continue
                _, _, _, _, dx, dy = _display_matrix(box, rot)
                matrix = _mat_mul((1, 0, 0, 1, dx, dy), piece.artwork)
                x0, y0, x1, y1 = piece.clip
                clip = f"{x0:.6f} {y0:.6f} {x1-x0:.6f} {y1-y0:.6f} re W n "
            if src_pi not in names:
                names[src_pi] = sheet.add_resource(fx, pikepdf.Name.XObject, prefix="NUp")
            name = names[src_pi]
            a, b, c, d, e, f = matrix
            sheet.contents_add(out_doc.make_stream(
                f"q {clip}{a:.6f} {b:g} {c:g} {d:.6f} {e:.6f} {f:.6f} cm {name} Do Q\n".encode("latin-1")))
            if border:
                x0, y0, x1, y1 = rects[slot_i]
                sheet.contents_add(out_doc.make_stream(
                    (f"q 0 0 0 RG 0.4 w {x0:.2f} {y0:.2f} "
                     f"{x1 - x0:.2f} {y1 - y0:.2f} re S Q\n").encode("latin-1")))
            placed += 1
        marks = layout.marks(pieces) if layout is not None else _crop_mark_segments(mark_rects)
        if marks:
            sheet.contents_add(out_doc.make_stream(_crop_mark_stream(marks)))
        sheet.contents_coalesce()
        if sheet_progress is not None:
            sheet_progress(sheet_i, n_sheets, 1)
    return tr('Fertig. {p0} Seiten auf {p1} Blatt ({p2}×{p3}).').format(
        p0=placed, p1=n_sheets, p2=cols, p3=rows)
