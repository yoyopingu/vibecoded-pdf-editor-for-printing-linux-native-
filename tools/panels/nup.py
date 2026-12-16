"""N-Up ordering, placement and vector output shared with the print dialog."""
import math
import os
import tempfile
from dataclasses import dataclass

import pikepdf

from tools.i18n import tr
from tools.pagebox import _visible_size
from tools.panels._cropmarks import _crop_mark_segments, _crop_mark_stream
from tools.panels._imposition import (_slot_placement, _flatten_annots,
                                      form_factory, full_scale_problem)
from tools.panels._press_boxes import PressBoxes, resolve_sheet

def _nup_sheet_count(n_pages, n_slot, mode):
    return n_pages if mode == 1 else math.ceil(n_pages / n_slot)


def _nup_sheet_pages(n_pages, n_slot, mode, sheet):
    """Share source ordering between preview and export.

    Cut-and-stack deals consecutive runs into separate piles, in reading order
    across the grid. Padding belongs at the end of those runs, not at the end
    of a sequential sheet list, or cutting an uneven job scrambles its order.
    The older modes retain their single-page repeat convenience.
    """
    if mode == 1 or (n_pages == 1 and mode == 0):
        return [sheet] * n_slot
    sheets = _nup_sheet_count(n_pages, n_slot, mode)
    pages = [(slot * sheets + sheet if mode == 2 else sheet * n_slot + slot)
             for slot in range(n_slot)]
    return [page if page < n_pages else None for page in pages]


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
class NUpLayout:
    params: tuple
    press: tuple
    mode: str
    page_marks: bool

    @property
    def slots(self):
        cols, rows = self.params[-2:]
        return _nup_slot_rects(self.params, cols * rows)

    def page_rect(self, size, slot):
        if self.mode == "actual":
            problem = _full_scale_problem(*size, self.params)
            if problem:
                raise ValueError(problem)
        return _nup_page_rect(*size, slot, 1.0 if self.mode == "actual" else None,
                              self.mode)

    def marks(self, page_rects):
        if not self.page_marks:
            return self.press[2]
        # A tight gutter may leave no room for a tick. Never draw a piece
        # mark over neighbouring artwork or outside the physical sheet.
        width, height = self.params[:2]
        marks = []
        for segment in _crop_mark_segments(page_rects):
            x0, y0, x1, y1 = segment
            left, right = sorted((x0, x1))
            bottom, top = sorted((y0, y1))
            if left < .25 or bottom < .25 or right > width - .25 or top > height - .25:
                continue
            if any(left < r + .25 and right > l - .25
                   and bottom < t + .25 and top > b - .25 for l, b, r, t in page_rects):
                continue
            marks.append(segment)
        return self.press[2] + marks

    def piece(self, rect, slot):
        return slot if self.mode == "cut" else rect


@dataclass(frozen=True)
class NUpSettings:
    cols: int
    rows: int
    order: int
    margins: tuple
    gaps: tuple
    media_target: tuple
    bleed_target: tuple
    press: PressBoxes
    mode: str
    page_marks: bool

    @property
    def cells(self):
        return self.cols * self.rows

    def auto_size(self, source_width, source_height):
        top, bottom, left, right = self.margins
        gh, gv = self.gaps
        auto_w = source_width * self.cols + left + right + gh * (self.cols - 1)
        auto_h = source_height * self.rows + top + bottom + gv * (self.rows - 1)
        return auto_w, auto_h

    def sheet_size(self, *source_size):
        w, h, _ = resolve_sheet(*self.auto_size(*source_size), (0, 0, 0, 0),
                                self.media_target)
        return w, h

    def layout(self, width, height):
        bw, bh, origin = self.press.bleed_frame(width, height, self.bleed_target)
        press = self.press.box_geometry(bw, bh, origin, (0, 0, width, height))
        x0, y0, x1, y1 = press[0]
        top, bottom, left, right = self.margins
        mt, mb, ml, mr = height - y1 + top, y0 + bottom, x0 + left, width - x1 + right
        gh, gv = self.gaps
        slot_w = (width - ml - mr - gh * (self.cols - 1)) / self.cols
        slot_h = (height - mt - mb - gv * (self.rows - 1)) / self.rows
        if slot_w <= 1 or slot_h <= 1:
            raise ValueError(tr("Abstände zu groß — kein Platz für Inhalt."))
        params = (width, height, mt, mb, ml, mr, gh, gv,
                  slot_w, slot_h, self.cols, self.rows)
        return NUpLayout(params, press, self.mode, self.page_marks)


def write_nup(src, out, pages, representative, settings, report):
    """Measure and validate the captured view before replacing any output."""
    report.check()
    with pikepdf.open(src) as pdf:
        pages = [i for i in pages if i < len(pdf.pages)]
        if not pages:
            raise ValueError(tr("Keine Seiten ausgewaehlt."))
        representative = representative if representative in pages else pages[0]
        layout = settings.layout(*settings.sheet_size(*_visible_size(pdf.pages[representative])))
        if settings.mode == "actual":
            max_w = max_h = 0.0
            for index in pages:
                report.check()
                w, h = _visible_size(pdf.pages[index])
                max_w, max_h = max(w, max_w), max(h, max_h)
            problem = _full_scale_problem(max_w, max_h, layout.params)
            if problem:
                raise ValueError(problem)
    cells = settings.cells
    positions = [pages[i] if i is not None else None
                 for sheet in range(_nup_sheet_count(len(pages), cells, settings.order))
                 for i in _nup_sheet_pages(len(pages), cells, settings.order, sheet)]
    with tempfile.TemporaryDirectory(prefix=".copyshop-nup-",
                                     dir=os.path.dirname(os.path.abspath(out))) as temp:
        staged = os.path.join(temp, "layout.pdf")
        _, summary = _build_nup(src, staged, positions, layout.params, cells, report,
                                layout=layout)
        report.check()
        os.replace(staged, out)
    return out, summary


def _build_nup(src, out, src_pages, params, n_slot, report, crop_marks=False,
               fixed_scale=None, border=False, layout=None):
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
                                    crop_marks, fixed_scale, border, layout)
        report(tr("Schreibe Datei …"))
        report.check()
        out_doc.save(out)
    return out, summary


def _write_nup_sheets(src_doc, out_doc, src_pages, params, n_slot, report,
                      crop_marks, fixed_scale, border, layout):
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
        sheet = out_doc.add_blank_page(page_size=(out_w, out_h))
        if layout is not None:
            bleed, trim = layout.press[:2]
            sheet.obj["/CropBox"] = sheet.mediabox
            sheet.obj["/BleedBox"] = pikepdf.Array(bleed)
            sheet.obj["/TrimBox"] = pikepdf.Array(trim)
        mark_rects = []
        names = {}   # one resource name per page, even when it fills several slots
        for slot_i in range(n_slot):
            page_i = sheet_i * n_slot + slot_i
            if page_i >= len(src_pages): break
            src_pi = src_pages[page_i]
            if src_pi is None or src_pi >= len(src_doc.pages): continue
            fx, box, rot = _form_for(src_pi)
            slot = rects[slot_i]
            if layout is None:
                s, tx, ty = _slot_placement(box, rot, slot, fixed_scale=fixed_scale)
                matrix = (s, 0, 0, s, tx, ty)
                if crop_marks:
                    mark_rects.append(_nup_page_rect(*_visible_size(src_doc.pages[src_pi]),
                                                     slot, fixed_scale))
            else:
                pw, ph = _visible_size(src_doc.pages[src_pi])
                x0, y0, x1, y1 = layout.page_rect((pw, ph), slot)
                sx, sy = (x1 - x0) / pw, (y1 - y0) / ph
                _, dx, dy = _slot_placement(box, rot, (0, 0, pw, ph), fixed_scale=1.0)
                matrix = (sx, 0, 0, sy, x0 + sx * dx, y0 + sy * dy)
                mark_rects.append(layout.piece((x0, y0, x1, y1), slot))
            if src_pi not in names:
                names[src_pi] = sheet.add_resource(fx, pikepdf.Name.XObject, prefix="NUp")
            name = names[src_pi]
            clip = ""
            if layout is not None:
                x0, y0, x1, y1 = slot
                clip = f"{x0:.6f} {y0:.6f} {x1-x0:.6f} {y1-y0:.6f} re W n "
            a, b, c, d, e, f = matrix
            sheet.contents_add(out_doc.make_stream(
                f"q {clip}{a:.6f} {b:g} {c:g} {d:.6f} {e:.6f} {f:.6f} cm {name} Do Q\n".encode("latin-1")))
            if border:
                x0, y0, x1, y1 = rects[slot_i]
                sheet.contents_add(out_doc.make_stream(
                    (f"q 0 0 0 RG 0.4 w {x0:.2f} {y0:.2f} "
                     f"{x1 - x0:.2f} {y1 - y0:.2f} re S Q\n").encode("latin-1")))
            placed += 1
        marks = layout.marks(mark_rects) if layout is not None else _crop_mark_segments(mark_rects)
        if marks:
            sheet.contents_add(out_doc.make_stream(_crop_mark_stream(marks)))
        sheet.contents_coalesce()
    return tr('Fertig. {p0} Seiten auf {p1} Blatt ({p2}×{p3}).').format(
        p0=placed, p1=n_sheets, p2=cols, p3=rows)
