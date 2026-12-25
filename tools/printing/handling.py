"""Print-dialog imposition: poster tiles, n-up sheets, booklet spreads.

The dialog already subsets the job and runs Comments & Forms. This module
turns that prepared file into sheet-sized pages. Physical Poster tiles are
then fitted once to the printer's printable area; other imposed jobs go to
spool.py at 100 % so CUPS cannot fit them a second time.

No Qt. The spooler prints this file. The dialog composites source rasters
using the same sheet geometry and ordering — rasterising the imposed PDF
inside the printing-module test process trips a heap fault.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import math
import os

from tools.pagebox import MM_TO_PT, displayed_size, is_quarter_turned
from tools.printing.progress import page_update
from tools.panels._imposition import (
    FIT_EPS_PT, form_factory, _flatten_annots, _slot_placement)


class _NullProgress:
    cancelled = False

    def __call__(self, _message):
        pass

    def check(self):
        pass


def _reporter(progress):
    return progress if progress is not None else _NullProgress()


def poster_steps(paper_w, paper_h, overlap_mm):
    """Tile advance shared by counting, vector placement and the preview.

    Bound excessive overlaps to 90% of each sheet axis, as placement has
    always done, so a small custom sheet cannot produce a zero/negative step.
    """
    overlap_pt = max(0.0, float(overlap_mm or 0.0)) * MM_TO_PT
    return (max(paper_w - overlap_pt, paper_w * 0.1),
            max(paper_h - overlap_pt, paper_h * 0.1))


def poster_grid(src_w, src_h, paper_w, paper_h, tile_pct, overlap_mm=0):
    """Columns, rows and scale for one source page tiled onto `paper_*`.

    The first tile covers a full sheet; each subsequent tile adds only
    sheet minus overlap. Count that actual coverage so the requested scale
    never loses the right or bottom edge. An exact 200% A4 job needs 2×2
    without overlap and 3×3 with a small overlap.
    """
    scale = max(10.0, float(tile_pct or 100)) / 100.0
    pw = max(float(paper_w), 1e-6)
    ph = max(float(paper_h), 1e-6)
    dx, dy = poster_steps(pw, ph, overlap_mm)
    # Apply the tolerance in points, not to the ratio: subtracting .01
    # from the ratio silently discarded several points of real edge content.
    cols = max(1, 1 + math.ceil((float(src_w) * scale - pw - FIT_EPS_PT) / dx))
    rows = max(1, 1 + math.ceil((float(src_h) * scale - ph - FIT_EPS_PT) / dy))
    return cols, rows, scale


def cut_mark_geometry(paper_w, paper_h, length=10.0, inset=6.0):
    """Inward tick geometry in top-left coordinates, shortened on tiny stock."""
    paper_w = max(float(paper_w), 1e-6)
    paper_h = max(float(paper_h), 1e-6)
    inset = max(0.0, min(float(inset), paper_w / 4.0, paper_h / 4.0))
    length_x = max(0.0, min(float(length), paper_w / 2.0 - inset))
    length_y = max(0.0, min(float(length), paper_h / 2.0 - inset))
    return (
        (inset, inset, 1, 1, length_x, length_y),
        (paper_w - inset, inset, -1, 1, length_x, length_y),
        (inset, paper_h - inset, 1, -1, length_x, length_y),
        (paper_w - inset, paper_h - inset, -1, -1, length_x, length_y),
    )


def _inward_cut_marks(paper_w, paper_h, length=10.0, inset=6.0):
    """L-shaped crop marks sitting on the tile, not outside it.

    The shared crop-mark helper offsets outward from a trim box, which on a
    poster tile is the paper edge — those strokes would land off the sheet.
    Acrobat draws the ticks on the tile so they survive the cut.
    """
    ops = ["q", "0 0 0 RG", "0.5 w"]
    for x, y, dx, dy, lx, ly in cut_mark_geometry(
            paper_w, paper_h, length=length, inset=inset):
        pdf_y = paper_h - y
        if lx:
            ops.append(f"{x:.2f} {pdf_y:.2f} m {x + dx * lx:.2f} {pdf_y:.2f} l S")
        if ly:
            ops.append(f"{x:.2f} {pdf_y:.2f} m {x:.2f} {pdf_y - dy * ly:.2f} l S")
    ops.append("Q")
    return ("\n".join(ops)).encode("latin-1")


def pdf_label_text(text):
    """The single-line Helvetica label alphabet shared by preview and output."""
    return str(text or "").encode("latin-1", "replace").decode("latin-1")


def _pdf_literal(text):
    s = pdf_label_text(text)
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _tile_id(row, col):
    """A1 is top-left, then A2, B1; rows continue Z, AA, AB without repeats."""
    n = int(row) + 1
    letters = ""
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{col + 1}"


def poster_label_prefix(model, pos, pdf_path):
    """Identify the displayed source page, including foreign page-manager pages."""
    try:
        uid = model.order[pos]
        path, _orig = model.page_source(uid, pdf_path)
    except Exception:
        path = pdf_path
    return f"{os.path.basename(path or pdf_path)}  p.{pos + 1}"


def poster_tag(prefix, tile):
    return pdf_label_text(f"{prefix}  {tile}")


def _visual_size(box, rot):
    w = max(float(box[2] - box[0]), 1e-6)
    h = max(float(box[3] - box[1]), 1e-6)
    if is_quarter_turned(rot):
        return h, w
    return w, h


def _selected_pages(pages, count):
    """Reject stale selections instead of silently printing an incomplete job."""
    selected = list(range(count)) if pages is None else list(pages)
    if any(type(page) is not int or page < 0 or page >= count for page in selected):
        raise ValueError("imposition: invalid source page selection")
    if not selected:
        raise RuntimeError("imposition: no pages to impose")
    return selected


def build_poster_pdf(src, pages, paper_pts, tile_pct, overlap_mm, cut_marks,
                     labels, dest, label_name="", page_labels=None,
                     page_paper_pts=None, progress=None):
    """One source page → N paper-sized tiles. Returns the number of tiles.

    `pages` are 0-based indices into `src`. `paper_pts` is the required
    oriented sheet as (width, height). Comments & Forms must already have
    been applied — this only places what it is given.
    """
    from pikepdf import Pdf, Page, Stream, Name, Dictionary

    report = _reporter(progress)
    if not paper_pts:
        raise ValueError("poster: a known paper size is required")
    paper_w, paper_h = float(paper_pts[0]), float(paper_pts[1])
    src_doc = Pdf.open(src)
    out_doc = None
    try:
        report.check()
        _flatten_annots(src_doc)
        n_src = len(src_doc.pages)
        pages = _selected_pages(pages, n_src)

        overlap_mm = max(0.0, float(overlap_mm or 0.0))
        want_marks = bool(cut_marks)
        want_labels = bool(labels)
        name = label_name or os.path.basename(src)
        form_for = form_factory(src_doc)
        out_doc = Pdf.new()
        font = Dictionary(Type=Name.Font, Subtype=Name.Type1,
                          BaseFont=Name.Helvetica)

        plan = []
        for order_i, src_i in enumerate(pages):
            report.check()
            fx, box, rot = form_for(src_i)
            vw, vh = _visual_size(box, rot)
            pw, ph = paper_w, paper_h
            if page_paper_pts is not None and order_i < len(page_paper_pts):
                pw, ph = map(float, page_paper_pts[order_i])
            layout = poster_layout((vw, vh), (pw, ph), tile_pct, overlap_mm)
            if page_labels is not None and order_i < len(page_labels):
                prefix = page_labels[order_i]
            else:
                prefix = f"{name}  p.{src_i + 1}"
            plan.append((fx, box, rot, layout, prefix))

        total = sum(layout.count for _, _, _, layout, _ in plan)
        output_pages = range(total)
        tiled = 0
        for fx, box, rot, layout, prefix in plan:
            paper_w, paper_h = layout.paper
            scaled_w, scaled_h = layout.artwork
            step_w, step_h = layout.step
            offset_x, offset_y = layout.artwork_offset
            mark_ops = _inward_cut_marks(paper_w, paper_h) if want_marks else None
            for row in range(layout.rows):    # row 0 = top of the page
                for col in range(layout.columns):
                    report.check()
                    page_update(report, "layout", output_pages, tiled,
                                "Druckbögen werden aufgebaut…", sheet=True)
                    sheet = Page(out_doc.add_blank_page(
                        page_size=(paper_w, paper_h)))
                    xobj = sheet.add_resource(fx, Name.XObject, prefix="Pst")
                    tx = offset_x - col * step_w
                    # Both preview and tiling use an inset from the top of
                    # the assembled sheets. PDF coordinates grow upwards.
                    ty = paper_h - scaled_h - offset_y + row * step_h
                    rect = (tx, ty, tx + scaled_w, ty + scaled_h)
                    s, cmx, cmy = _slot_placement(
                        box, rot, rect, fixed_scale=layout.scale)
                    # Clip to the sheet so a neighbour's overlap does not
                    # paint off the tile — printers clip MediaBox, tests
                    # render it.
                    ops = [
                        "q",
                        f"0 0 {paper_w:.4f} {paper_h:.4f} re W n",
                        f"{s:.6f} 0 0 {s:.6f} {cmx:.6f} {cmy:.6f} cm {xobj} Do",
                        "Q",
                    ]
                    sheet.contents_add(
                        Stream(out_doc, ("\n".join(ops) + "\n").encode("latin-1")))
                    if mark_ops is not None:
                        sheet.contents_add(Stream(out_doc, mark_ops))
                    if want_labels:
                        fname = sheet.add_resource(font, Name.Font, prefix="Lbl")
                        tag = poster_tag(prefix, _tile_id(row, col))
                        text = (
                            f"q BT {fname} 7 Tf 8 {paper_h - 14:.2f} Td "
                            f"({_pdf_literal(tag)}) Tj ET Q\n"
                        )
                        sheet.contents_add(
                            Stream(out_doc, text.encode("latin-1")))
                    sheet.contents_coalesce()
                    page_update(report, "layout", output_pages, tiled,
                                "Druckbögen werden aufgebaut…", 1, sheet=True)
                    tiled += 1

        report.check()
        out_doc.save(dest)
        report.check()
        return tiled
    finally:
        src_doc.close()
        if out_doc is not None:
            try:
                out_doc.close()
            except Exception:
                pass


NUP_GRID = {2: (2, 1), 4: (2, 2), 6: (3, 2), 9: (3, 3), 16: (4, 4)}


def nup_grid(count):
    """(cols, rows) for a pages-per-sheet count. 2→2×1, 4→2×2, 6→3×2, …"""
    count = int(count or 4)
    for n, grid in NUP_GRID.items():
        if count <= n:
            return grid
    return (4, 4)


def nup_order(n, cols, rows, order):
    """Slot permutation matching the concept JS `nupOrder`.

    Visual slots are row-major (top-left is 0). The returned list maps
    visual slot i → offset within the sheet's page block.
    """
    n = max(1, int(n))
    order = order or "h"
    if order in ("v", "vr"):
        cells = [r * cols + c for c in range(cols) for r in range(rows)]
    else:
        cells = list(range(n))
    cells = cells[:n]
    if order in ("hr", "vr"):
        cells = list(reversed(cells))
    # `cells` is traversal order, whereas consumers need visual slot -> page.
    # Those are different permutations for a non-square vertical grid (6-up).
    return [cells.index(i) for i in range(n)]


# The three scaling modes, in the order the dialog's radio buttons sit in
# (tools/printing/dialog.py: An Seite anpassen / Feste Groesse / Auf
# bedruckbaren Bereich verkleinern).
FIT, FIXED, SHRINK = 0, 1, 2


def size_scale(source, printable, mode, percent, *, units_per_pt=1.0):
    """Output units per source point. Unknown stock has no fit constraint."""
    if mode == FIXED:
        return units_per_pt * percent / 100.0
    if printable is None:
        return units_per_pt
    width, height = source
    fit = min(printable[0] / max(width, 1.0), printable[1] / max(height, 1.0))
    return fit if mode == FIT else min(units_per_pt, fit)


def size_orientation(paper_pts, orient_idx, page_size, *, physical=False):
    """Return the Size-mode sheet and whether to turn the displayed page.

    On known physical stock, Automatic turns the content into portrait
    stock axes. In a PDF file it can instead orient each sheet independently.
    Explicit Portrait and Landscape preserve the displayed content direction.
    """
    if paper_pts is None:
        return None, False
    short, long = sorted(paper_pts)
    if orient_idx == 0 and physical:
        sheet = (short, long)
        return sheet, rotation_to_fit(page_size, sheet)
    landscape = orient_idx == 2 or (orient_idx == 0 and page_size[0] > page_size[1])
    return ((long, short) if landscape else (short, long)), False


def sheet_size(paper_pts, orient_idx, sizes, mode, *, physical=False):
    """Sheet geometry shared by preview and imposition, in displayed points."""
    if not paper_pts or not sizes:
        return None
    if mode == "booklet":
        return size_orientation(paper_pts, 2, sizes[0])[0]
    if orient_idx == 0 and mode in ("poster", "nup"):
        return tuple(sorted(paper_pts))
    return size_orientation(paper_pts, orient_idx, sizes[0])[0]


def poster_sheet_sizes(paper_pts, orient_idx, sizes, *, physical=False,
                       tile_pct=200, overlap_mm=0):
    """One oriented stock size per source page for Poster preview and output.

    Automatic compares the actual tile counts and keeps portrait on a tie.
    """
    if not paper_pts or not sizes:
        return []
    short, long = sorted(map(float, paper_pts))
    if orient_idx != 0:
        sheet = (long, short) if orient_idx == 2 else (short, long)
        return [sheet] * len(sizes)
    sheets = []
    for w, h in sizes:
        portrait = poster_grid(w, h, short, long, tile_pct, overlap_mm)
        landscape = poster_grid(w, h, long, short, tile_pct, overlap_mm)
        portrait_count = portrait[0] * portrait[1]
        landscape_count = landscape[0] * landscape[1]
        sheets.append((long, short) if landscape_count < portrait_count
                      else (short, long))
    return sheets


def rotation_to_fit(size, slot):
    """Turn only when it increases the fitted page; square pages stay put."""
    w, h = size
    sw, sh = slot
    return min(sw / h, sh / w) > min(sw / w, sh / h) + 1e-9


@dataclass(frozen=True)
class PreviewSlot:
    page: int
    rect: tuple             # x, y, width, height from the sheet's top left
    rotate: bool = False
    border: tuple = None    # the enclosing n-up cell, if requested


@dataclass(frozen=True)
class PreviewSheet:
    size: tuple
    slots: tuple
    grid: tuple = ()


@dataclass(frozen=True)
class PosterLayout:
    paper: tuple
    artwork: tuple
    scale: float
    columns: int
    rows: int
    step: tuple

    @property
    def size(self):
        """Bounds of the assembled sheets, including unused stock at the edges."""
        return (max(self.artwork[0], self.paper[0] + (self.columns - 1) * self.step[0]),
                max(self.artwork[1], self.paper[1] + (self.rows - 1) * self.step[1]))

    @property
    def artwork_offset(self):
        full_w, full_h = self.size
        art_w, art_h = self.artwork
        return (full_w - art_w) / 2, (full_h - art_h) / 2

    @property
    def count(self):
        return self.columns * self.rows


def poster_layout(size, paper, tile_pct, overlap_mm):
    columns, rows, scale = poster_grid(*size, *paper, tile_pct, overlap_mm)
    width, height = size
    return PosterLayout(paper, (width * scale, height * scale), scale,
                        columns, rows, poster_steps(*paper, overlap_mm))


def preview_sheets(sizes, paper_pts, orient_idx, mode, opts, *, physical=False):
    """Compose source rasters with the same geometry/order as vector output.

    Multiple and Booklet return one layout per output side. Poster returns
    a grid per selected source page. Both use artwork from the source PDFs.
    """
    if not sizes or not paper_pts:
        return []
    sheets = []
    if mode == "poster":
        tile_pct = opts.get("tile_pct", 200)
        overlap = opts.get("overlap_mm", 0)
        paper_sizes = poster_sheet_sizes(
            paper_pts, orient_idx, sizes, physical=physical,
            tile_pct=tile_pct, overlap_mm=overlap)
        return [poster_layout(size, paper, tile_pct, overlap)
                for size, paper in zip(sizes, paper_sizes)]
    sw, sh = sheet_size(paper_pts, orient_idx, sizes, mode, physical=physical)
    grid = ()
    if mode == "nup":
        rotate = opts.get("nup_rotate", True)
        params = nup_layout((sw, sh), opts.get("count", 4), sizes, rotate)
        margin, gap, cw, ch = params[2], params[6], params[8], params[9]
        cols, rows = grid = params[10:12]
        count = cols * rows
        page_list = _nup_page_list(len(sizes), cols, rows, opts.get("order", "h"))
        faces = [page_list[i:i + count] for i in range(0, len(page_list), count)]
        cells = [(margin + c * (cw + gap), margin + r * (ch + gap), cw, ch)
                 for r in range(rows) for c in range(cols)]
    else:
        faces = booklet_faces(len(sizes), opts.get("bind", "left"),
                              opts.get("side", "both"), opts.get("sheet_from", 1),
                              opts.get("sheet_to", 0))
        cells = [(0, 0, sw / 2, sh), (sw / 2, 0, sw / 2, sh)]
        rotate = opts.get("booklet_rotate", True)
    for face in faces:
        slots = []
        for i, cell in zip(face, cells):
            if i is None:
                continue
            x, y, cw, ch = cell
            w, h = sizes[i]
            turn = bool(rotate and rotation_to_fit((w, h), (cw, ch)))
            if turn:
                w, h = h, w
            scale = min(cw / w, ch / h)
            rect = (x + (cw - w * scale) / 2, y + (ch - h * scale) / 2,
                    w * scale, h * scale)
            slots.append(PreviewSlot(i, rect, turn,
                                    cell if mode == "nup" and opts.get("border") else None))
        sheets.append(PreviewSheet((sw, sh), tuple(slots), grid))
    return sheets


def _rotated_for_slots(src, slot, work, progress=None):
    """Keep rotation separate from fitting; both booklet and n-up always fit."""
    import tempfile
    from pikepdf import Pdf
    report = _reporter(progress)
    with Pdf.open(src) as doc:
        changed = False
        for page in doc.pages:
            report.check()
            if rotation_to_fit(displayed_size(page), slot):
                page.rotate(90, relative=True)
                changed = True
        if not changed:
            return src
        fd, rotated = tempfile.mkstemp(suffix="_print_rot.pdf")
        os.close(fd)
        work.append(rotated)
        report.check()
        doc.save(rotated)
        report.check()
        return rotated


def _nup_page_list(n_src, cols, rows, order):
    """Source indices (or None) in visual-slot order, padded to whole sheets."""
    count = cols * rows
    perm = nup_order(count, cols, rows, order)
    n_sheets = max(1, math.ceil(max(n_src, 1) / count))
    out = []
    for s in range(n_sheets):
        start = s * count
        for i in range(count):
            src = start + perm[i]
            out.append(src if src < n_src else None)
    return out


def _nup_params(paper_w, paper_h, cols, rows):
    """Layout tuple `_build_nup` expects, on the dialog's paper.

    Small gutter, not the sidebar tool's crop-mark / custom-sheet UI.
    """
    margin = 4.0 * MM_TO_PT
    gap = 3.0 * MM_TO_PT
    slot_w = (paper_w - 2 * margin - gap * (cols - 1)) / cols
    slot_h = (paper_h - 2 * margin - gap * (rows - 1)) / rows
    if slot_w <= 1.0 or slot_h <= 1.0:
        margin = gap = 1.0 * MM_TO_PT
        slot_w = (paper_w - 2 * margin - gap * (cols - 1)) / cols
        slot_h = (paper_h - 2 * margin - gap * (rows - 1)) / rows
    if slot_w <= 1.0 or slot_h <= 1.0:
        # Keep positive cells even for the smallest custom stock.
        margin = gap = min(paper_w / (2 * (cols + 1)),
                           paper_h / (2 * (rows + 1)), margin)
        slot_w = (paper_w - gap * (cols + 1)) / cols
        slot_h = (paper_h - gap * (rows + 1)) / rows
    return (paper_w, paper_h, margin, margin, margin, margin,
            gap, gap, slot_w, slot_h, cols, rows)


def nup_layout(paper, count, sizes, auto_rotate):
    """Choose one grid for the job without changing the selected sheet axes.

    With auto-rotate enabled, compare the ordinary and transposed grids. A
    quarter turn within the ordinary grid alone misses the larger cells a
    transposed 2-up or 6-up grid can give the same pages. Compare occupied
    area after the best per-page turn, keeping the original grid on ties.
    """
    cols, rows = nup_grid(count)
    params = _nup_params(*paper, cols, rows)
    if not auto_rotate or cols == rows:
        return params

    def occupied_area(grid):
        sw, sh = grid[8:10]
        return math.fsum(
            w * h * max(min(sw / w, sh / h), min(sw / h, sh / w)) ** 2
            for w, h in sizes)

    alternate = _nup_params(*paper, rows, cols)
    return alternate if occupied_area(alternate) > occupied_area(params) + FIT_EPS_PT else params


@contextmanager
def _imposition_source(src, pages, report):
    """Trim explicit selections before slot indexing, and own intermediate
    files across both subsetting and rotation failures."""
    import tempfile
    from pikepdf import Pdf
    from tools.ghostscript import unlink

    work = []
    try:
        report.check()
        with Pdf.open(src) as doc:
            n_src = len(doc.pages)
            subset = src
            if pages is not None:
                pages = _selected_pages(pages, n_src)
                if pages != list(range(n_src)):
                    fd, subset = tempfile.mkstemp(suffix="_impose_sub.pdf")
                    work.append(subset)
                    os.close(fd)
                    with Pdf.new() as out:
                        for p in pages:
                            report.check()
                            out.pages.append(doc.pages[p])
                        out.save(subset)
                    n_src = len(pages)
            if not n_src:
                raise RuntimeError("no pages to impose")
        yield subset, n_src, work
    finally:
        unlink(*work)


def build_nup_pdf(src, pages, paper_pts, count, order, border, auto_rotate,
                  dest, progress=None):
    """Impose the selected pages with the same grid and fit as the preview."""
    from pikepdf import Pdf
    from tools.panels.nup import _build_nup

    report = _reporter(progress)
    if not paper_pts:
        raise ValueError("n-up: a known paper size is required")
    with _imposition_source(src, pages, report) as (subset, n_src, work):
        sizes = []
        cols, rows = nup_grid(count)
        if auto_rotate and cols != rows:
            with Pdf.open(subset) as doc:
                for page in doc.pages:
                    report.check()
                    sizes.append(displayed_size(page))
        params = nup_layout(tuple(map(float, paper_pts)), count, sizes, auto_rotate)
        slot_w, slot_h, cols, rows = params[8:12]
        count = cols * rows
        if auto_rotate:
            subset = _rotated_for_slots(subset, (slot_w, slot_h), work, report)

        src_pages = _nup_page_list(n_src, cols, rows, order)

        def sheet_progress(index, total, completed):
            page_update(report, "layout", range(total), index,
                        "Druckbögen werden aufgebaut…", completed, sheet=True)

        _build_nup(subset, dest, src_pages, params, count, report,
                   border=bool(border), sheet_progress=sheet_progress)
        report.check()
        return len(src_pages) // count


def booklet_faces(n_pages, bind="left", side="both", sheet_from=1, sheet_to=None):
    """Imposed faces after bind, Acrobat sheet range, and front/back subset.

    One face is [left, right] as 0-based source indexes (None = blank).
    Physical sheets are pairs of faces; `sheet_from`/`sheet_to` are 1-based
    on that list. The order itself is `_booklet_sides` — the Broschüre
    tool's saddle-stitch, not a second copy of it.
    """
    from tools.panels._imposition import _booklet_sides
    sides = _booklet_sides(n_pages)
    if (bind or "left") == "right":
        sides = [list(reversed(pair)) for pair in sides]
    n_phys = max(1, (len(sides) + 1) // 2)
    frm = max(1, int(sheet_from or 1))
    to = int(n_phys if sheet_to in (None, 0) else sheet_to)
    frm = min(frm, n_phys)
    to = max(frm, min(to, n_phys))
    picked = []
    for i in range(frm - 1, to):
        front = sides[2 * i] if 2 * i < len(sides) else None
        back = sides[2 * i + 1] if 2 * i + 1 < len(sides) else None
        if side in ("both", "front", None) and front is not None:
            picked.append(front)
        if side in ("both", "back") and back is not None:
            picked.append(back)
    return picked or sides[:1]


def build_booklet_pdf(src, pages, paper_pts, bind, side, sheet_from, sheet_to,
                      auto_rotate, dest, progress=None):
    """Saddle-stitch 2-up on a landscape sheet. Returns the number of faces.

    The order and the Form-XObject placement are the Broschüre tool's:
    `_booklet_sides` and `_build_impose`. This only sizes the sheet from
    the dialog's paper (landscape of that size, two pages per face),
    applies bind / front-back / sheet range. Fitting is always required for
    booklet output; Automatisch drehen only controls an extra quarter turn.
    """
    from tools.panels._imposition import _build_impose

    report = _reporter(progress)
    if not paper_pts:
        raise ValueError("booklet: a known paper size is required")

    sheet_h, sheet_w = sorted(map(float, paper_pts))
    half_w = sheet_w / 2.0
    halves = [(0.0, 0.0, half_w, sheet_h), (half_w, 0.0, sheet_w, sheet_h)]
    with _imposition_source(src, pages, report) as (subset, n_src, work):
        faces = booklet_faces(n_src, bind=bind, side=side,
                              sheet_from=sheet_from, sheet_to=sheet_to)
        sheets = [list(zip(face, halves)) for face in faces]
        if auto_rotate:
            subset = _rotated_for_slots(subset, (half_w, sheet_h), work, report)

        def sheet_progress(index, total, completed):
            page_update(report, "layout", range(total), index,
                        "Druckbögen werden aufgebaut…", completed, sheet=True)

        _build_impose(subset, dest, sheets, sheet_w, sheet_h, True,
                      report, lambda _placed, _nsheets: "",
                      sheet_progress=sheet_progress)
        report.check()
        return len(sheets)
