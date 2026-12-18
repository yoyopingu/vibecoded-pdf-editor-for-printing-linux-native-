"""Screen-only outlines shared by the document and Scale/Crop previews."""
from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QPen


BOX_COLOURS = {
    "MediaBox": "#576574",
    "CropBox": "#1751ac",
    "BleedBox": "#bd2847",
    "TrimBox": "#008154",
    "ArtBox": "#8243a0",
}


def paint_boxes(painter, sheet, width, height, boxes):
    sx, sy = sheet.width() / width, sheet.height() / height
    painter.save()
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for index, (name, (x0, y0, x1, y1)) in enumerate(boxes.items()):
        rect = QRectF(sheet.x() + x0 * sx, sheet.y() + (height - y1) * sy,
                      (x1 - x0) * sx, (y1 - y0) * sy)
        colour = QColor(BOX_COLOURS[name])
        pen = QPen(colour, 1, (Qt.PenStyle.SolidLine, Qt.PenStyle.DashLine,
                              Qt.PenStyle.DotLine)[index % 3])
        painter.setPen(pen)
        # Keep sheet-edge strokes inside the pixmap. Interior boxes keep their
        # true position so the preview can be used to judge the slug/bleed.
        painter.drawRect(rect.adjusted(
            .5 if x0 == 0 else 0, .5 if y1 == height else 0,
            -.5 if x1 == width else 0, -.5 if y0 == 0 else 0))
    painter.restore()
