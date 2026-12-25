"""Shared geometry for prepared pages in Scale/Crop and imposition."""
from collections import defaultdict
from dataclasses import dataclass, replace
import os
import shutil
import tempfile
from typing import NamedTuple, Optional

import pikepdf

from tools.i18n import tr
from tools.pagebox import (_box_rect, _display_matrix, _inherited_rotate, _mat_inv, _mat_mul,
                           _visible_box, _visible_size, apply_visible_transform,
                           transform_rect)
from tools.panels._cropmarks import _crop_mark_stream, _trim_mark_segments
from tools.paper import MM_TO_PT


DEFAULT_TRIM_MM = 3


def resolve_sheet(pw, ph, media_margins, media_target):
    """Return sheet dimensions and signed (top, bottom, left, right) margins."""
    top, bottom, left, right = media_margins
    if media_target is None:
        width, height = pw - left - right, ph - top - bottom
    else:
        kind, value = media_target
        if kind == "percent":
            width, height = pw * value, ph * value
        else:
            width, height = value
        left = right = (pw - width) / 2
        top = bottom = (ph - height) / 2
        media_margins = (top, bottom, left, right)
    if width < 1 or height < 1:
        raise ValueError(tr("Ränder zu groß — von der Seite bleibt nichts übrig."))
    return width, height, media_margins


def _intersection(a, b):
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return (x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None


def declared_piece_boxes(page, extra_rotation=0):
    visible = _visible_box(page)
    display = _display_matrix(visible, _inherited_rotate(page) + extra_rotation)

    def inside(name, outer):
        try:
            return _intersection(_box_rect(page.obj[name]), outer) or outer
        except (IndexError, KeyError, TypeError, ValueError):
            return outer

    bleed = inside("/BleedBox", visible)
    trim = inside("/TrimBox", bleed)
    return transform_rect(bleed, display), transform_rect(trim, display)


def read_piece_boxes(sources, report):
    """Read declared piece boxes once per source file, without loading pixels."""
    by_file = defaultdict(list)
    for path, index, rotation in sources:
        by_file[path].append((index, rotation))
    boxes = {}
    for path, entries in by_file.items():
        report.check()
        with pikepdf.open(path) as pdf:
            for index, rotation in entries:
                report.check()
                boxes[path, index, rotation] = declared_piece_boxes(pdf.pages[index], rotation)
    return boxes


class PressLayout(NamedTuple):
    """Where one page's boxes, artwork and marks sit on its sheet."""
    bleed: tuple
    trim: tuple
    artwork: tuple          # matrix from the source page to the sheet
    marks: tuple            # line segments


@dataclass(frozen=True)
class PressBoxes:
    bleed: tuple
    trim: tuple
    placement: str
    offset: tuple
    marks: Optional[str]
    trim_size: tuple = None
    safety: float = 0
    factors: tuple = (1, 1)
    trim_offset: tuple = None
    crop_scale: str = None
    bleed_size: tuple = None

    @property
    def has_boxes(self):
        return bool(any(self.bleed) or any(self.trim) or self.trim_size or self.marks
                    or any(self.offset) or self.placement in ("safe", "custom", "fill")
                    or self.bleed_size is not None)

    def bleed_frame(self, width, height, bleed_target):
        bw, bh = width, height
        if bleed_target is not None and bleed_target[0] == "size":
            bw, bh = bleed_target[1]
            if bw > width + 0.001 or bh > height + 0.001:
                raise ValueError(tr("Die BleedBox passt nicht in die Blattgröße."))
            # A standard size can differ from a source sheet by PDF rounding.
            bw, bh = min(bw, width), min(bh, height)
        return bw, bh, ((width - bw) / 2, (height - bh) / 2)

    def on_sheet(self, width, height, source_width, source_height, margins, bleed_target,
                 declared=None):
        """Fit the bleed area inside the sheet before laying out trim and ink."""
        outer = (0.0, 0.0, width, height)
        dx, dy = -margins[2], -margins[1]
        if bleed_target is None:
            # Unchanged follows the source, even when the sheet adds stock.
            # Cutting the sheet can still clip the source box at its edges.
            visible = (0.0, 0.0, source_width, source_height)
            source_bleed = declared[0] if declared is not None else visible
            move = (1, 0, 0, 1, dx, dy)
            bleed = _intersection(transform_rect(source_bleed, move), outer)
            if bleed is None:
                raise ValueError(tr("Die BleedBox liegt außerhalb der gewählten Fläche."))
            return self.layout(bleed[2] - bleed[0], bleed[3] - bleed[1],
                               source_width, source_height, margins,
                               origin=bleed[:2], source_offset=(dx, dy),
                               outer_sheet=outer,
                               artwork_area=source_bleed if self.bleed_size is not None else None)
        bw, bh, origin = self.bleed_frame(width, height, bleed_target)
        return self.layout(bw, bh, source_width, source_height, margins,
                           origin=origin, source_offset=(dx, dy), outer_sheet=outer)

    def box_geometry(self, width, height, origin, outer_sheet=None):
        sheet = (origin[0], origin[1], origin[0] + width, origin[1] + height)
        # Marks may use the slug between the BleedBox and the sheet's outer
        # edge (the MediaBox), while the artwork and trim stay in the box.
        outer = outer_sheet or sheet
        bleed = _inset(sheet, self.bleed)
        if self.bleed_size is not None:
            bw, bh = self.bleed_size
            cx = (bleed[0] + bleed[2]) / 2
            cy = (bleed[1] + bleed[3]) / 2
            bleed = (cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2)
        if self.trim_offset is not None:
            # A job specified as "A4 plus 3 mm" fixes the finished size and
            # grows bleed outwards. Centre the finished piece on each sheet.
            tw, th = self.trim_size
            x = (sheet[0] + sheet[2] - tw) / 2 + self.trim_offset[0]
            y = (sheet[1] + sheet[3] - th) / 2 - self.trim_offset[1]
            trim = (x, y, x + tw, y + th)
            bleed = _inset(trim, tuple(-edge for edge in self.trim))
        elif self.trim_size is not None:
            tw, th = self.trim_size
            x = (bleed[0] + bleed[2] - tw) / 2
            y = (bleed[1] + bleed[3] - th) / 2
            # Avoid declaring a TrimBox outside BleedBox by a rounding error.
            trim = (max(bleed[0], x), max(bleed[1], y),
                    min(bleed[2], x + tw), min(bleed[3], y + th))
            if tw > bleed[2] - bleed[0] + 0.001 or th > bleed[3] - bleed[1] + 0.001:
                raise ValueError(tr("Die TrimBox passt nicht in die BleedBox."))
        else:
            trim = _inset(bleed, self.trim)
        # The Beschnitt size fields can grow the BleedBox back into the slug
        # between the chosen area and the sheet, so the containment limit is
        # the sheet, not the area the format selector chose.
        if (min(bleed[2] - bleed[0], bleed[3] - bleed[1]) < 1
                or min(bleed[0] - outer[0], bleed[1] - outer[1],
                       outer[2] - bleed[2], outer[3] - bleed[3]) < -0.001):
            raise ValueError(tr("Die BleedBox liegt außerhalb der gewählten Fläche."))
        if (min(trim[2] - trim[0], trim[3] - trim[1]) < 1
                or any(delta < -0.001 for delta in (
                    trim[0] - bleed[0], trim[1] - bleed[1],
                    bleed[2] - trim[2], bleed[3] - trim[3]))):
            raise ValueError(tr("Die TrimBox passt nicht in die BleedBox."))

        segments = _trim_mark_segments(trim, bleed, outer, self.marks) if self.marks else []
        return bleed, trim, segments

    def layout(self, width, height, source_width, source_height,
               margins=(0, 0, 0, 0), origin=(0, 0), source_offset=None,
               outer_sheet=None, artwork_area=None):
        bleed, trim, segments = self.box_geometry(width, height, origin, outer_sheet)
        frame = bleed
        if self.placement == "safe":
            # Keep even edge-to-edge artwork inside the finished cut. Offsets
            # consume room on one side, so reserve that space before fitting.
            mx = self.safety + abs(self.offset[0])
            my = self.safety + abs(self.offset[1])
            frame = _inset(trim, (mx, my, mx, my))
            if frame[2] <= frame[0] or frame[3] <= frame[1]:
                raise ValueError(tr("Abstand und Versatz sind zu groß für das Endformat."))
        if self.crop_scale and self.placement == "actual":
            # Scale the page contents into the resulting BleedBox, including
            # the size-field adjustments: stretch ignores proportions, cut
            # covers the BleedBox (overflow trimmed), fit contains it (white
            # bands on the short axis).
            bx, by = bleed[0], bleed[1]
            bw, bh = bleed[2] - bx, bleed[3] - by
            ax, ay, ar, at = artwork_area or (0, 0, source_width, source_height)
            aw, ah = ar - ax, at - ay
            sx = bw / aw
            sy = bh / ah
            if self.crop_scale == "cut":
                sx = sy = max(sx, sy)
            elif self.crop_scale == "fit":
                sx = sy = min(sx, sy)
            dx = bx + (bw - aw * sx) / 2 - ax * sx + self.offset[0]
            dy = by + (bh - ah * sy) / 2 - ay * sy - self.offset[1]
        else:
            sx = (frame[2] - frame[0]) / source_width
            sy = (frame[3] - frame[1]) / source_height
            if self.placement in ("fit", "safe"):
                sx = sy = min(sx, sy)
            elif self.placement == "fill":
                sx = sy = max(sx, sy)
            elif self.placement == "actual":
                sx = sy = 1.0
            elif self.placement == "custom":
                sx, sy = self.factors
            if self.placement == "actual" and source_offset is not None:
                # At 100% the source keeps its position inside MediaBox, which
                # is the source page shifted by the MediaBox Ränder.
                dx = source_offset[0] + self.offset[0]
                dy = source_offset[1] - self.offset[1]
            else:
                dx = (frame[0] + frame[2] - source_width * sx) / 2 + self.offset[0]
                dy = (frame[1] + frame[3] - source_height * sy) / 2 - self.offset[1]
                if self.placement == "actual":
                    top, bottom, left, right = margins
                    dx += (right - left) / 2
                    dy += (top - bottom) / 2
        matrix = (sx, 0, 0, sy, dx, dy)
        if (dx >= bleed[2] or dy >= bleed[3] or dx + sx * source_width <= bleed[0]
                or dy + sy * source_height <= bleed[1]):
            raise ValueError(tr("Das Motiv liegt außerhalb der BleedBox."))

        return PressLayout(bleed, trim, matrix, segments)


def _inset(box, edges):
    left, top, right, bottom = edges
    return box[0] + left, box[1] + bottom, box[2] - right, box[3] - top


@dataclass(frozen=True)
class PagePreparation:
    margins: tuple
    media_target: tuple
    bleed_target: tuple
    boxes: PressBoxes

    @property
    def changes_page(self):
        return bool(self.boxes.has_boxes or self.bleed_target is not None
                    or self.media_target is not None or any(self.margins))

    @property
    def needs_declared_boxes(self):
        return self.bleed_target is None

    def geometry(self, source_width, source_height, declared=None):
        width, height, edges = resolve_sheet(
            source_width, source_height, self.margins, self.media_target)
        press = self.boxes.on_sheet(width, height, source_width, source_height,
                                    edges, self.bleed_target, declared)
        return (width, height), edges, press


def _bake_print_appearances(pdf, selected):
    """Put printable stamps/form values through the same transform as ink.

    QPDF flattens at document scope. Temporarily detach unselected pages'
    annotations and restore their original form catalog so they stay editable.
    """
    untouched = []
    has_target_annotations = False
    for index, page in enumerate(pdf.pages):
        annots = page.obj.get("/Annots")
        if not annots:
            continue
        if selected is None or index in selected:
            has_target_annotations = True
        else:
            untouched.append((page, annots))
    if not has_target_annotations:
        return
    acroform = pdf.Root.get("/AcroForm")
    if acroform is not None:
        pdf.generate_appearance_streams()
    for page, _ in untouched:
        del page.obj["/Annots"]
    pdf.flatten_annotations("print")
    # QPDF can leave a printable annotation behind when it has no usable
    # appearance. Its coordinates would not follow the artwork transform,
    # so publishing the page would silently move or lose the printed mark.
    for index, page in enumerate(pdf.pages):
        if selected is not None and index not in selected:
            continue
        for annot in page.obj.get("/Annots", []):
            flags = int(annot.get("/F", 0))
            if (flags & 4 and not flags & (1 | 2)
                    and annot.get("/Subtype") != pikepdf.Name.Popup):
                raise RuntimeError(tr(
                    "Ausgewählte Stempel oder Markierungen konnten nicht "
                    "für den Druck übernommen werden."))
    for page, annots in untouched:
        page.obj["/Annots"] = annots
    if untouched and acroform is not None:
        # A field may have widgets on multiple pages. Keep the parent if it
        # still has a widget, and drop baked widget entries from its kids.
        widgets = {a.objgen for _, annots in untouched for a in annots
                   if str(a.get("/Subtype")) == "/Widget"}

        def remaining(field):
            kids = field.get("/Kids")
            if kids is not None:
                children = [kid for kid in kids if remaining(kid)]
                field["/Kids"] = pikepdf.Array(children)
                return bool(children)
            return field.objgen in widgets

        acroform["/Fields"] = pikepdf.Array(
            [field for field in acroform.get("/Fields", []) if remaining(field)])
        pdf.Root["/AcroForm"] = acroform


def write_press_boxes(src, out, positions, margins, media_target, crop_target, settings, report):
    changed = 0
    preparation = PagePreparation(margins, media_target, crop_target, settings)
    write_boxes = settings.has_boxes or crop_target is not None
    # The default finished-size inset alone is a box edit. Leave the original
    # page coordinates and editable forms intact when no layout edit was made.
    default_trim_only = (all(abs(edge - DEFAULT_TRIM_MM * MM_TO_PT) < .001
                             for edge in settings.trim)
                         and not replace(preparation, boxes=replace(
                             settings, trim=(0, 0, 0, 0))).changes_page)
    directory = os.path.dirname(os.path.abspath(out))
    with tempfile.TemporaryDirectory(prefix=".folio-boxes-", dir=directory) as stage:
        staged = os.path.join(stage, "layout.pdf")
        if not preparation.changes_page:
            # Opening and saving through QPDF rewrites even a job that
            # requests no layout changes. Keep this copy byte-for-byte.
            report.check()
            shutil.copyfile(src, staged)
            report.check()
            os.replace(staged, out)
            return 0
        with pikepdf.open(src) as pdf:
            report.check()
            if not default_trim_only:
                _bake_print_appearances(pdf, positions)
            for index, page in enumerate(pdf.pages):
                report.check()
                if positions is not None and index not in positions:
                    continue
                declared = (declared_piece_boxes(page)
                            if preparation.needs_declared_boxes
                            else None)
                (width, height), _, press = preparation.geometry(*_visible_size(page), declared=declared)
                bleed, trim, placement, marks = press
                visible = _visible_box(page)
                display = _display_matrix(visible, _inherited_rotate(page))
                if default_trim_only:
                    page.obj["/TrimBox"] = pikepdf.Array(transform_rect(trim, _mat_inv(display)))
                    changed += 1
                    continue
                matrix = _mat_mul(display, placement)
                source_bleed = transform_rect(bleed, _mat_inv(matrix))
                # Clip in original page coordinates, before the move/scale,
                # to both the source CropBox and the new BleedBox.
                clip = (max(visible[0], source_bleed[0]), max(visible[1], source_bleed[1]),
                        min(visible[2], source_bleed[2]), min(visible[3], source_bleed[3]))
                clip = (clip[0], clip[1], max(clip[0], clip[2]), max(clip[1], clip[3]))
                apply_visible_transform(page, pdf, matrix, clip, width, height)
                # The new sheet is measured in points, regardless of the
                # original page's user-space unit. CropBox stays the sheet
                # (MediaBox); the BleedBox section defines /BleedBox inside it.
                if "/UserUnit" in page.obj:
                    del page.obj["/UserUnit"]
                if write_boxes:
                    page.obj["/BleedBox"] = pikepdf.Array(bleed)
                    # Trim defaults to CropBox in PDF. Write it explicitly even
                    # with zero insets so it follows the smaller BleedBox.
                    page.obj["/TrimBox"] = pikepdf.Array(trim)
                if marks:
                    page.contents_add(pdf.make_stream(_crop_mark_stream(marks)))
                changed += 1
            report.check()
            pdf.save(staged)
        report.check()
        os.replace(staged, out)
    return changed
