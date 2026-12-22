"""
Distances for the guides that stay on every page, drawn like the dimension
lines of a technical drawing.

A chain along the top (vertical guides) and down the left (horizontal guides)
reads edge – line – line – edge. The guide under the pointer also gets its
distance to both parallel edges, next to the pointer. Both follow the visible
part of the sheet, so a zoomed page still shows its numbers.
"""
from PyQt6.QtCore import Qt, QPointF, QRectF
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen

PINNED_COLOUR = QColor(255, 140, 0)
MM_PER_PT = 25.4 / 72.0

_INSET = 16          # px from the visible sheet edge to a chain
_OFFSET = 24         # px between the pointer and its guide's own distances
_TICK = 4


def chain(positions, extent):
    """The stretches between the sheet's edges and the guides on it, in the
    units given. Guides off the sheet (set on a larger page) measure nothing."""
    inside = sorted(p for p in positions if 0 < p < extent)
    if not inside:
        return []
    stops = [0.0, *inside, float(extent)]
    return [(a, b) for a, b in zip(stops, stops[1:]) if b - a > 0.1]


def label(points):
    return f"{round(points * MM_PER_PT, 1):g} mm"


def paint(painter, bounds, sheet, horizontal, vertical, focus=None):
    """Draw the distances.

    `sheet` is (left_px, top_px, px_per_pt, width_pt, height_pt), `horizontal`
    and `vertical` are the guides in points from the sheet's top-left corner,
    and `focus` is (axis, position_pt, pointer or None).
    """
    left, top, scale, width, height = sheet
    view = bounds.intersected(QRectF(left, top, width * scale, height * scale))
    if view.isEmpty() or not (horizontal or vertical):
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    font = QFont()
    font.setPointSize(8)
    painter.setFont(font)
    taken = []

    def dimension(across, a, b, at):
        """One stretch from `a` to `b` pt; `across` runs left to right, at
        height `at`, otherwise top to bottom at `at` pixels from the left."""
        origin = left if across else top
        first, last = origin + a * scale, origin + b * scale
        low = max(first, view.left() if across else view.top())
        high = min(last, view.right() if across else view.bottom())
        if high <= low:
            return
        point = (lambda p, q: QPointF(p, q)) if across else (lambda p, q: QPointF(q, p))
        painter.setPen(QPen(PINNED_COLOUR, 1))
        painter.drawLine(point(first, at), point(last, at))
        for end in (first, last):
            painter.drawLine(point(end, at - _TICK), point(end, at + _TICK))
        text = label(b - a)
        metrics = QFontMetricsF(font)
        box = QRectF(0, 0, metrics.horizontalAdvance(text) + 8, metrics.height() + 2)
        box.moveCenter(point((low + high) / 2, at))
        # Narrow stretches would pile their numbers up: step the later one aside.
        step = QPointF(0, box.height() + 1) if across else QPointF(box.width() + 1, 0)
        for _ in range(8):
            if not any(box.intersects(other) for other in taken):
                break
            box.translate(step)
        taken.append(box)
        painter.fillRect(box, PINNED_COLOUR)
        painter.setPen(QColor(0, 0, 0))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)

    # The left column first: in the shared corner it is then the top row that
    # steps down, under its own stretch, rather than a left number sideways.
    for a, b in chain(horizontal, height):
        dimension(False, a, b, view.left() + _INSET)
    for a, b in chain(vertical, width):
        dimension(True, a, b, view.top() + _INSET)

    if focus is not None:
        axis, position, pointer = focus
        pointer = pointer if pointer is not None else view.center()
        across = axis == "v"
        extent = width if across else height
        if 0 <= position <= extent:
            if across:
                at = min(pointer.y() + _OFFSET, view.bottom() - _INSET)
            else:
                at = min(pointer.x() + 2 * _OFFSET, view.right() - 2 * _OFFSET)
            dimension(across, 0.0, position, at)
            dimension(across, position, extent, at)
    painter.restore()
