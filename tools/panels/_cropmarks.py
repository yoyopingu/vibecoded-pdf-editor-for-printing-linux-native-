"""
Crop / cut marks. Shared by the Crop tool and N-Up.
"""
from tools.i18n import tr
from tools.paper import MM_TO_PT


DEFAULT_TRIM_MARK_PATTERN = "guides"


def _trim_mark_segments(trim, bleed, stock, pattern, *, strict=True, obstacles=()):
    """Lay out marks in stock coordinates; imposed pieces can omit tight marks."""
    tx0, ty0, tx1, ty1 = trim
    bx0, by0, bx1, by1 = bleed
    sx0, sy0, sx1, sy1 = stock
    if pattern == "outline":
        return _trim_outline(trim, stock, strict)

    segments = []
    for tx, bx, dx in ((tx0, bx0, -1), (tx1, bx1, 1)):
        for ty, by, dy in ((ty0, by0, -1), (ty1, by1, 1)):
            horizontal = _mark_span(bx, ty, dx, 0, stock, obstacles, strict)
            vertical = _mark_span(by, tx, dy, 1, stock, obstacles, strict)
            if horizontal:
                segments.append((horizontal[0], ty, horizontal[1], ty))
            if vertical:
                segments.append((tx, vertical[0], tx, vertical[1]))
    if pattern == "registration":
        # Mid-edge targets let operators check front/back alignment against
        # transmitted light. Fit each cross in the same slug as the ticks.
        mx, my = (tx0 + tx1) / 2, (ty0 + ty1) / 2
        sides = ((bx0, sx0, -1, my, False), (bx1, sx1, 1, my, False),
                 (by0, sy0, -1, mx, True), (by1, sy1, 1, mx, True))
        for edge, limit, direction, axis, transpose in sides:
            cross = _registration_cross(edge, limit, direction, axis)
            if transpose:
                cross = tuple((y0, x0, y1, x1) for x0, y0, x1, y1 in cross)
            if cross and not all(_mark_clear(line, stock, obstacles) for line in cross):
                cross = ()
            if not cross and strict:
                raise ValueError(tr("Für Passkreuze rund um die BleedBox mindestens 1,2 mm Platz lassen."))
            segments.extend(cross)
    if pattern == "guides":
        # Reference the trim edge so the offset stays 1 mm even with bleed.
        # The guides are on the waste side and between the perpendicular cuts.
        x_guides = _guide_spans(tx0, tx1, 7)
        y_guides = _guide_spans(ty0, ty1, 7)
        for x in (tx0 - MM_TO_PT, tx1 + MM_TO_PT):
            if sx0 + .3 <= x <= sx1 - .3:
                segments.extend((x, start, x, end) for start, end in y_guides)
            elif strict:
                raise ValueError(tr("Für die Hilfslinien rund um die TrimBox mindestens 1,2 mm Platz lassen."))
        for y in (ty0 - MM_TO_PT, ty1 + MM_TO_PT):
            if sy0 + .3 <= y <= sy1 - .3:
                segments.extend((start, y, end, y) for start, end in x_guides)
            elif strict:
                raise ValueError(tr("Für die Hilfslinien rund um die TrimBox mindestens 1,2 mm Platz lassen."))
    return segments


def _mark_clear(segment, stock, obstacles):
    """Keep the complete stroke inside stock and clear of other artwork."""
    x0, y0, x1, y1 = segment
    left, right = sorted((x0, x1))
    bottom, top = sorted((y0, y1))
    sx0, sy0, sx1, sy1 = stock
    if left < sx0 + .25 or bottom < sy0 + .25 or right > sx1 - .25 or top > sy1 - .25:
        return False
    return not any(left < r + .25 and right > l - .25
                   and bottom < t + .25 and top > b - .25 for l, b, r, t in obstacles)


def _trim_outline(trim, stock, strict):
    # Put the full stroke in waste. Its inside edge is the straightedge line.
    x0, y0, x1, y1 = trim
    sx0, sy0, sx1, sy1 = stock
    inset = .25
    sides = ((x0, sx0, -1, (x0 - inset, y0, x0 - inset, y1)),
             (x1, sx1, 1, (x1 + inset, y0, x1 + inset, y1)),
             (y0, sy0, -1, (x0, y0 - inset, x1, y0 - inset)),
             (y1, sy1, 1, (x0, y1 + inset, x1, y1 + inset)))
    segments = [segment for edge, limit, direction, segment in sides
                if (limit - edge) * direction >= .55]
    if strict and len(segments) != 4:
        raise ValueError(tr("Für die Schnittkontur rund um die TrimBox mindestens 0,2 mm Platz lassen."))
    return segments


def _registration_cross(edge, limit, direction, axis):
    # Keep the centre at a fixed offset so a gutter and an outer margin
    # produce matching targets when the sheet is flipped.
    offset = 2.5
    half = min(2, (limit - edge) * direction - offset - .3)
    if half < .5:
        return ()
    centre = edge + direction * offset
    return ((centre - half, axis, centre + half, axis),
            (centre, axis - half, centre, axis + half))


def _guide_spans(low, high, length):
    span = high - low
    half_length = min(length / 2, span / 12)
    return [(low + span * fraction - half_length, low + span * fraction + half_length)
            for fraction in (1 / 6, 5 / 6)]


def _mark_span(edge, across, direction, axis, stock, obstacles, strict):
    low, high = stock[axis], stock[axis + 2]
    room = ((edge - low) if direction < 0 else (high - edge)) - .3
    cross = 1 - axis
    # Shorten a tick to the first neighbouring piece in its path. Rejecting
    # the whole preferred length would leave no corner marks in narrow gutters.
    for box in obstacles:
        if not box[cross] - .3 <= across <= box[cross + 2] + .3:
            continue
        near, far = ((edge - box[axis + 2], edge - box[axis]) if direction < 0
                     else (box[axis] - edge, box[axis + 2] - edge))
        if far >= 0:
            room = min(room, near - .3)
    if room < 1.3:
        if strict:
            raise ValueError(tr("Für Schnittmarken rund um die BleedBox mindestens 0,6 mm Platz lassen."))
        return None
    gap = min(2, room - 1)
    start = edge + direction * gap
    extent = min(7, room - gap)
    return start, start + direction * extent


def _crop_mark_segments(rects, length=7.0, gap=2.0, *, bleed_rects=None):
    """Fixed-length corner ticks and edge guides for legacy mark callers."""
    # Iterators must not be consumed twice by zip, and an incomplete bleed
    # list must not silently drop marks from the remaining pieces.
    rects = tuple(rects)
    bleeds = rects if bleed_rects is None else tuple(bleed_rects)
    if len(rects) != len(bleeds):
        raise ValueError(tr("Zu jeder Schnittbox muss eine BleedBox angegeben werden."))
    segs = []
    for (x0, y0, x1, y1), (bl, bb, br, bt) in zip(rects, bleeds):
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
