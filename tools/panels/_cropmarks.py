"""
Crop / cut marks. Shared by the Crop tool and N-Up.
"""
from tools.i18n import tr
from tools.paper import MM_TO_PT


def _trim_mark_segments(trim, bleed, stock, pattern):
    """Keep corner ticks in the slug and optional guides in the final waste strips."""
    tx0, ty0, tx1, ty1 = trim
    bx0, by0, bx1, by1 = bleed
    sx0, sy0, sx1, sy1 = stock
    compact = pattern == "compact"
    gap, length = (1, 4) if compact else (2, 7)
    error = (tr("Für kurze Schnittmarken rund um die BleedBox mindestens 0,9 mm Platz lassen.")
             if compact else
             tr("Für Schnittmarken rund um die BleedBox mindestens 1,2 mm Platz lassen."))
    segments = []
    for tx, bx, dx in ((tx0, bx0, -1), (tx1, bx1, 1)):
        for ty, by, dy in ((ty0, by0, -1), (ty1, by1, 1)):
            ax, ex = _mark_span(bx, sx0, sx1, dx, gap, length, error)
            ay, ey = _mark_span(by, sy0, sy1, dy, gap, length, error)
            segments.extend(((ax, ty, ex, ty), (tx, ay, tx, ey)))
    if pattern == "guides":
        # Reference the trim edge so the offset stays 1 mm even with bleed.
        # The guides are on the waste side and between the perpendicular cuts.
        x_guides = _guide_spans(tx0, tx1, length)
        y_guides = _guide_spans(ty0, ty1, length)
        for x in (tx0 - MM_TO_PT, tx1 + MM_TO_PT):
            if not sx0 + .3 <= x <= sx1 - .3:
                raise ValueError(tr("Für die Hilfslinien rund um die TrimBox mindestens 1,2 mm Platz lassen."))
            segments.extend((x, start, x, end) for start, end in y_guides)
        for y in (ty0 - MM_TO_PT, ty1 + MM_TO_PT):
            if not sy0 + .3 <= y <= sy1 - .3:
                raise ValueError(tr("Für die Hilfslinien rund um die TrimBox mindestens 1,2 mm Platz lassen."))
            segments.extend((start, y, end, y) for start, end in x_guides)
    return segments


def _guide_spans(low, high, length):
    span = high - low
    half_length = min(length / 2, span / 12)
    return [(low + span * fraction - half_length, low + span * fraction + half_length)
            for fraction in (1 / 6, 5 / 6)]


def _mark_span(edge, low, high, direction, gap, length, error):
    start = edge + direction * gap
    limit = (low + .3) if direction < 0 else (high - .3)
    extent = min(length, (limit - start) * direction)
    if extent < 1:
        raise ValueError(error)
    return start, start + direction * extent


def _crop_mark_segments(rects, length=7.0, gap=2.0, *, bleed_rects=None):
    """L-shaped crop/cut marks at each rectangle corner: two short line segments
    per corner, offset outward from the trim by `gap` and `length` long (PDF
    points). Returns a flat list of (x0, y0, x1, y1) line segments. Shared by the
    N-Up page marks and the Crop tool's size marks. If bleed differs from
    trim, the ticks stay aligned with the trim and start outside the bleed."""
    segs = []
    for (x0, y0, x1, y1), (bl, bb, br, bt) in zip(
            rects, rects if bleed_rects is None else bleed_rects):
        # Corner marks (L-shaped: a horizontal + a vertical tick at each corner).
        for cx, cy, bx, by, dx, dy in ((x0, y0, bl, bb, -1, -1), (x1, y0, br, bb, 1, -1),
                                       (x0, y1, bl, bt, -1, 1), (x1, y1, br, bt, 1, 1)):
            segs.append((bx + dx * gap, cy, bx + dx * (gap + length), cy))  # horizontal
            segs.append((cx, by + dy * gap, cx, by + dy * (gap + length)))  # vertical
        # Centre marks: on each side, TWO short lines that run ALONG the edge
        # (in the outer margin). Each sits ~2/3 of the way from the page centre
        # toward its corner — so the two marks are closer to the corner marks
        # than to each other, with a wide clear gap in the middle.
        mx = (x0 + x1) / 2; my = (y0 + y1) / 2
        off_x = (x1 - x0) / 2 * (2.0 / 3.0)   # mark centre offset from the side midpoint
        off_y = (y1 - y0) / 2 * (2.0 / 3.0)
        hl = length / 2.0                     # half the mark length
        # Top & bottom edges → horizontal segments near each corner.
        for yy, dy in ((bt, 1), (bb, -1)):
            oy = yy + dy * gap
            for sx in (mx - off_x, mx + off_x):
                segs.append((sx - hl, oy, sx + hl, oy))
        # Left & right edges → vertical segments near each corner.
        for xx, dx in ((bl, -1), (br, 1)):
            ox = xx + dx * gap
            for sy in (my - off_y, my + off_y):
                segs.append((ox, sy - hl, ox, sy + hl))
    return segs


def _crop_marks_content_stream(rects, length=7.0, gap=2.0):
    """Build a PDF content stream (bytes) that strokes crop marks for `rects`
    as thin black lines. Appended to a page via `page.contents_add(Stream(...))`."""
    return _crop_mark_stream(_crop_mark_segments(rects, length, gap))


def _crop_mark_stream(segments):
    ops = ["q", "0 0 0 RG", "0.5 w"]
    for (a, b, c, d) in segments:
        ops.append(f"{a:.2f} {b:.2f} m {c:.2f} {d:.2f} l S")
    ops.append("Q")
    return ("\n".join(ops)).encode("latin-1")
