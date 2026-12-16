"""Shared geometry for prepared pages in Scale/Crop and imposition."""
from dataclasses import dataclass
import os
import shutil
import tempfile

import pikepdf

from tools.i18n import tr
from tools.pagebox import (_display_matrix, _inherited_rotate, _mat_inv, _mat_mul,
                           _visible_box, _visible_size, apply_visible_transform,
                           transform_rect)
from tools.panels._cropmarks import _crop_mark_stream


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


@dataclass(frozen=True)
class PressBoxes:
    bleed: tuple
    trim: tuple
    placement: str
    offset: tuple
    marks: bool
    trim_size: tuple = None
    safety: float = 0
    factors: tuple = (1, 1)
    trim_offset: tuple = None
    crop_scale: str = None

    @property
    def has_boxes(self):
        return bool(any(self.bleed) or any(self.trim) or self.trim_size or self.marks
                    or any(self.offset) or self.placement in ("safe", "custom", "fill"))

    def bleed_frame(self, width, height, bleed_target):
        bw, bh = width, height
        if bleed_target is not None and bleed_target[0] == "size":
            bw, bh = bleed_target[1]
            if bw > width + 0.001 or bh > height + 0.001:
                raise ValueError(tr("Die BleedBox passt nicht in die Blattgröße."))
            # A standard size can differ from a source sheet by PDF rounding.
            bw, bh = min(bw, width), min(bh, height)
        return bw, bh, ((width - bw) / 2, (height - bh) / 2)

    def on_sheet(self, width, height, source_width, source_height, margins, bleed_target):
        """Fit the bleed area inside the sheet before laying out trim and ink."""
        bw, bh, origin = self.bleed_frame(width, height, bleed_target)
        return self.layout(bw, bh, source_width, source_height, margins,
                           origin=origin, source_offset=(-margins[2], -margins[1]),
                           outer_sheet=(0.0, 0.0, width, height))

    def box_geometry(self, width, height, origin, outer_sheet=None):
        sheet = (origin[0], origin[1], origin[0] + width, origin[1] + height)
        # Marks may use the slug between the BleedBox and the sheet's outer
        # edge (the MediaBox), while the artwork and trim stay in the box.
        outer = outer_sheet or sheet
        bleed = _inset(sheet, self.bleed)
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
        if (min(bleed[2] - bleed[0], bleed[3] - bleed[1]) < 1
                or min(bleed[0] - sheet[0], bleed[1] - sheet[1],
                       sheet[2] - bleed[2], sheet[3] - bleed[3]) < -0.001):
            raise ValueError(tr("Die BleedBox liegt außerhalb der gewählten Fläche."))
        if (min(trim[2] - trim[0], trim[3] - trim[1]) < 1
                or any(delta < -0.001 for delta in (
                    trim[0] - bleed[0], trim[1] - bleed[1],
                    bleed[2] - trim[2], bleed[3] - trim[3]))):
            raise ValueError(tr("Die TrimBox passt nicht in die BleedBox."))

        segments = []
        if self.marks:
            # Align to trim but put the entire stroke in the slug, outside
            # bleed. Shorten it on tight stock and retain a stroke-width inset.
            for tx, bx, sign in ((trim[0], bleed[0], -1), (trim[2], bleed[2], 1)):
                for ty, by, vertical in ((trim[1], bleed[1], -1), (trim[3], bleed[3], 1)):
                    x = _mark_span(bx, outer[0], outer[2], sign)
                    y = _mark_span(by, outer[1], outer[3], vertical)
                    segments.extend(((x[0], ty, x[1], ty), (tx, y[0], tx, y[1])))
        return bleed, trim, segments

    def layout(self, width, height, source_width, source_height,
               margins=(0, 0, 0, 0), origin=(0, 0), source_offset=None,
               outer_sheet=None):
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
            # Scale the page contents into the chosen BleedBox: stretch ignores
            # proportions, cut covers the BleedBox (overflow trimmed), fit
            # contains it (white bands on the short axis).
            sx = width / source_width
            sy = height / source_height
            if self.crop_scale == "cut":
                sx = sy = max(sx, sy)
            elif self.crop_scale == "fit":
                sx = sy = min(sx, sy)
            dx = origin[0] + (width - source_width * sx) / 2 + self.offset[0]
            dy = origin[1] + (height - source_height * sy) / 2 - self.offset[1]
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

        return bleed, trim, matrix, segments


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

    def geometry(self, source_width, source_height):
        width, height, edges = resolve_sheet(
            source_width, source_height, self.margins, self.media_target)
        press = self.boxes.on_sheet(width, height, source_width, source_height,
                                    edges, self.bleed_target)
        return (width, height), edges, press


def _mark_span(edge, low, high, direction):
    start = edge + direction * 2
    limit = (low + 0.3) if direction < 0 else (high - 0.3)
    length = min(7, (limit - start) * direction)
    if length < 1:
        raise ValueError(tr("Für Schnittmarken rund um die BleedBox mindestens 1,2 mm Platz lassen."))
    return start, start + direction * length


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
    directory = os.path.dirname(os.path.abspath(out))
    with tempfile.TemporaryDirectory(prefix=".copyshop-boxes-", dir=directory) as stage:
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
            _bake_print_appearances(pdf, positions)
            for index, page in enumerate(pdf.pages):
                report.check()
                if positions is not None and index not in positions:
                    continue
                (width, height), _, press = preparation.geometry(*_visible_size(page))
                bleed, trim, placement, marks = press
                visible = _visible_box(page)
                display = _display_matrix(visible, _inherited_rotate(page))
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
