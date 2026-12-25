"""
Rulers down the edges of the page view, and the guides you pull out of them.

What Acrobat does, which is what this copies:

  * Ctrl+R shows and hides them.
  * The numbering starts at the top-left corner of the *page*, not of the
    window — so a reading is a distance into the sheet, which is the number
    anyone measuring a margin actually wants.
  * Dragging down from the top ruler leaves a horizontal guide; dragging right
    from the left ruler leaves a vertical one. Double-clicking a ruler drops a
    guide where you clicked.
  * A guide can be dragged to a new place, and dragged back onto its ruler to
    get rid of it. Right-clicking a ruler clears the guides on this page or in
    the whole document.

Beyond Acrobat: a cyan guide belongs to its page, while holding Shift pulls out
an orange one that stays on every page of the document and shows its distances
(tools/viewer/dimensions.py).

Millimetres, because this is a print shop: every paper size, margin and bleed
in the rest of the application is in millimetres and a ruler that disagreed
with them would be one more conversion to do in your head.

The page view and the output-sheet previews share all of this: GuideSurface for
the widget the lines are drawn on, GuideHost for the view that owns them.

The guides themselves are kept by the view in page coordinates, not in pixels
— see GuideHost. A guide 20 mm into the sheet stays 20 mm into
the sheet through a zoom, a scroll and a page turn, which is the whole point of
setting one.
"""
from PyQt6.QtCore import Qt, QPointF, QRectF, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen, QFont, QUndoCommand, QUndoStack
from PyQt6.QtWidgets import QMenu, QWidget

from tools.app_state import AppState
from tools.i18n import tr
from tools.viewer import dimensions
from tools.theme import _TV

RULER_THICKNESS = 22          # px; enough for a two-digit label and a tick
GUIDE_COLOUR = QColor(0, 170, 230)

# The bar is split across its width: labels near the outer edge, ticks growing
# in from the inner one, and a gap between them. Ticks that reached back under
# the numbers made both unreadable, so these are the only lengths that fit —
# a major tick stops 6 px short of the label baseline.
TICK_MAJOR     = 8
TICK_MINOR     = 4
LABEL_BASELINE = 10           # px from the outer edge


class GuideSurface:
    """Mixin for the widget under the rulers: draws the guides and lets one be
    dragged. The class using it declares
    `guide_moved = pyqtSignal(str, int, float, bool)`.

    A guide is named (axis, index, pinned): pinned ones are the orange lines
    that stay on every page.
    """

    GUIDE_GRAB_PX = 4          # how near the pointer counts as "on the guide"

    def _init_guides(self):
        # Guides, in this widget's pixels. The view owns them in page
        # coordinates and hands down where they land on screen.
        self._guides_h   = []     # y positions
        self._guides_v   = []     # x positions
        self._pinned_h   = []
        self._pinned_v   = []
        self._frame      = None   # the sheet, for measuring the pinned guides
        self._preview    = None   # ("h"|"v", px, pinned) while dragged out
        self._drag_guide = None   # the guide being moved
        self._hover      = None   # (guide, pointer) for its distances

    def set_guides(self, horizontal, vertical):
        """Where the page's guides sit in widget pixels, from the view."""
        if horizontal != self._guides_h or vertical != self._guides_v:
            self._guides_h = list(horizontal)
            self._guides_v = list(vertical)
            self._guides_changed()

    def set_pinned_guides(self, horizontal, vertical, frame):
        """The same for the pinned ones, with the sheet they are measured on:
        (left_px, top_px, px_per_pt, width_pt, height_pt), or None."""
        if (horizontal, vertical, frame) != (self._pinned_h, self._pinned_v, self._frame):
            self._pinned_h = list(horizontal)
            self._pinned_v = list(vertical)
            self._frame = frame
            self._guides_changed()

    def _guides_changed(self):
        self.update()

    def set_guide_preview(self, preview):
        """("h"|"v", px, pinned) while one is being dragged out of a ruler, or
        None."""
        if preview != self._preview:
            self._preview = preview
            self.update()

    def _guide_store(self, axis, pinned):
        if pinned:
            return self._pinned_h if axis == "h" else self._pinned_v
        return self._guides_h if axis == "h" else self._guides_v

    def _guide_at(self, point):
        """The guide under `point` as (axis, index, pinned), or None."""
        for pinned in (True, False):        # pinned ones are drawn on top
            for axis, at in (("h", point.y()), ("v", point.x())):
                for i, px in enumerate(self._guide_store(axis, pinned)):
                    if abs(at - px) <= self.GUIDE_GRAB_PX:
                        return (axis, i, pinned)
        return None

    def _guide_shape(self, guide):
        return (Qt.CursorShape.SplitVCursor if guide[0] == "h"
                else Qt.CursorShape.SplitHCursor)

    def _hover_guide(self, point):
        """Remember which pinned guide is pointed at; None when the pointer
        has left."""
        guide = self._drag_guide
        if guide is None and point is not None:
            guide = self._guide_at(point)
        hover = (guide, QPointF(point)) if guide and guide[2] and point is not None else None
        if hover != self._hover:
            self._hover = hover
            self.update()

    def _grab_guide(self, point):
        self._drag_guide = self._guide_at(point)
        return self._drag_guide is not None

    def _move_guide(self, point):
        if self._drag_guide is None:
            return False
        axis, index, pinned = self._drag_guide
        store = self._guide_store(axis, pinned)
        if 0 <= index < len(store):
            store[index] = point.y() if axis == "h" else point.x()
            self._hover_guide(point)
            self.update()
        return True

    def _release_guide(self):
        if self._drag_guide is None:
            return False
        axis, index, pinned = self._drag_guide
        self._drag_guide = None
        store = self._guide_store(axis, pinned)
        if 0 <= index < len(store):
            self.guide_moved.emit(axis, index, float(store[index]), pinned)
        return True

    def _paint_line(self, p, axis, pos):
        if axis == "h":
            p.drawLine(0, int(pos), self.width(), int(pos))
        else:
            p.drawLine(int(pos), 0, int(pos), self.height())

    def _paint_guides(self, p):
        for pinned, colour in ((False, GUIDE_COLOUR), (True, dimensions.PINNED_COLOUR)):
            p.setPen(QPen(colour, 1))
            for axis in ("h", "v"):
                for pos in self._guide_store(axis, pinned):
                    self._paint_line(p, axis, pos)
        if self._preview is not None:
            axis, pos, pinned = self._preview
            colour = dimensions.PINNED_COLOUR if pinned else GUIDE_COLOUR
            p.setPen(QPen(colour, 1, Qt.PenStyle.DashLine))
            self._paint_line(p, axis, pos)
        self._paint_dimensions(p)

    def _paint_dimensions(self, p):
        if self._frame is None:
            return
        left, top, scale = self._frame[:3]
        origin = {"h": top, "v": left}
        points = {axis: [(px - origin[axis]) / scale
                         for px in self._guide_store(axis, True)]
                  for axis in ("h", "v")}
        focus = None
        if self._preview is not None and self._preview[2]:
            # A line still being pulled out counts already, so it can be placed
            # by its numbers.
            axis, px, _ = self._preview
            position = (px - origin[axis]) / scale
            extent = self._frame[4 if axis == "h" else 3]
            if 0 <= position <= extent:
                points[axis].append(position)
                focus = (axis, position, None)
        elif self._hover is not None:
            (axis, index, _), pointer = self._hover
            if index < len(points[axis]):
                focus = (axis, points[axis][index], pointer)
        dimensions.paint(p, QRectF(self.rect()), self._frame,
                         points["h"], points["v"], focus)


class _GuideCommand(QUndoCommand):
    """One change to the guides: what each touched set held before and after."""

    text_edit = False   # the page view's stack is also asked what needs saving

    def __init__(self, host, changes):
        super().__init__()
        self._host = host
        self._changes = changes     # [(store, key, before, after)]

    def _apply(self, which):
        for store, key, *states in self._changes:
            lines = states[which]
            if lines is None:
                store.pop(key, None)
            else:
                store[key] = {axis: list(at) for axis, at in lines.items()}
        self._host._sync_rulers()

    def undo(self):
        self._apply(0)

    def redo(self):
        self._apply(1)


class GuideHost:
    """Mixin for a view with rulers: keeps the guides in points from the sheet's
    top-left corner, so they stay put through a zoom and a scroll.

    Page guides are filed under _guide_key(), pinned ones under
    _document_key(). The view provides both, _guide_surface(),
    _sheet_on_screen() -> (left_px, top_px, px_per_pt) or None, _sheet_size()
    in points and _rulers_shown().

    Every change to the guides is an undo step on _guide_stack().
    """

    _guides = None              # until _init_guide_host: no rulers, no guides

    def _init_guide_host(self):
        self._guide_stacks: dict = {}
        self._guides: dict = {}
        self._pinned: dict = {}
        for bar in (self._ruler_top, self._ruler_left):
            bar.guide_previewed.connect(self._preview_guide)
            bar.guide_dropped.connect(self._drop_guide)
            bar.clear_requested.connect(self._clear_guides)
        self._guide_surface().guide_moved.connect(self._guide_moved)

    def _guide_stack(self):
        key = self._document_key()
        if key not in self._guide_stacks:
            stack = self._guide_stacks[key] = QUndoStack(self)
            stack.indexChanged.connect(AppState.get().history_changed)
        return self._guide_stacks[key]

    def _copy_guides(self):
        return {(pinned, key): {axis: list(at) for axis, at in lines.items()}
                for pinned, store in enumerate((self._guides, self._pinned))
                for key, lines in store.items()}

    def _edit_guides(self, change):
        """Run `change` on the guides and record what it did as an undo step."""
        before = self._copy_guides()
        change()
        after = self._copy_guides()
        changes = [((self._guides, self._pinned)[pinned], key,
                    before.get((pinned, key)), after.get((pinned, key)))
                   for pinned, key in before.keys() | after.keys()
                   if before.get((pinned, key)) != after.get((pinned, key))]
        if changes:
            self._guide_stack().push(_GuideCommand(self, changes))

    def _guide_set(self, pinned):
        if pinned:
            return self._pinned, self._document_key()
        return self._guides, self._guide_key()

    def _document_guide_keys(self):
        # A page viewer belongs to one document. Shared preview panes override
        # this because their guide store spans several open documents.
        return tuple(self._guides)

    def _show_guides(self, sheet):
        surface = self._guide_surface()
        if sheet is None:
            surface.set_guides([], [])
            surface.set_pinned_guides([], [], None)
            return
        ox, oy, px_per_pt = sheet

        def on_screen(pinned):
            store, key = self._guide_set(pinned)
            lines = store.get(key, {"h": [], "v": []})
            return ([oy + y * px_per_pt for y in lines["h"]],
                    [ox + x * px_per_pt for x in lines["v"]])

        surface.set_guides(*on_screen(False))
        surface.set_pinned_guides(*on_screen(True), (*sheet, *self._sheet_size()))

    def _preview_guide(self, axis, px_along_ruler, pinned=False):
        """Dashed line following the drag out of a ruler."""
        if self._rulers_shown():
            self._guide_surface().set_guide_preview((axis, px_along_ruler, pinned))

    def _on_sheet(self, axis, px, sheet):
        """`px` in points from the sheet's edge, or None when it is off it."""
        ox, oy, px_per_pt = sheet
        origin = oy if axis == "h" else ox
        width, height = self._sheet_size()
        extent = (height if axis == "h" else width) * px_per_pt
        if not (-1 <= px - origin <= extent + 1):
            return None
        return (px - origin) / px_per_pt

    def _drop_guide(self, axis, px_along_ruler, pinned=False):
        """A guide was let go. Off the page it is discarded, which is also how
        an unwanted one is thrown away: drag it back over its ruler."""
        self._guide_surface().set_guide_preview(None)
        sheet = self._sheet_on_screen()
        if sheet is None:
            return
        pt = self._on_sheet(axis, px_along_ruler, sheet)
        if pt is None:
            return          # let go outside the sheet: nothing to measure from
        store, key = self._guide_set(pinned)
        self._edit_guides(
            lambda: store.setdefault(key, {"h": [], "v": []})[axis].append(pt))
        self._guide_surface().setFocus()    # so that Ctrl+Z comes here

    def _guide_moved(self, axis, index, px, pinned=False):
        """A guide was dragged across the page — or off it, which removes it."""
        sheet = self._sheet_on_screen()
        store, key = self._guide_set(pinned)
        lines = store.get(key)
        if sheet is None or lines is None or not (0 <= index < len(lines[axis])):
            return
        pt = self._on_sheet(axis, px, sheet)
        self._guide_surface().setFocus()
        if pt is None:
            self._edit_guides(lambda: lines[axis].pop(index))
        elif abs(pt - lines[axis][index]) * sheet[2] >= 0.5:
            self._edit_guides(lambda: lines[axis].__setitem__(index, pt))
        else:
            self._sync_rulers()     # only clicked: not a step to undo

    def _clear_guides(self, everywhere):
        def clear():
            if everywhere:
                for key in self._document_guide_keys():
                    self._guides.pop(key, None)
                self._pinned.pop(self._document_key(), None)
            else:
                self._guides.pop(self._guide_key(), None)

        self._edit_guides(clear)


class RulerCorner(QWidget):
    """The square where the two rulers meet.

    Left as a bare QWidget it showed through to whatever was behind it — a
    hole punched in the corner of the page view. It paints the rulers' own
    background and closes their two borders into one L, so the pair reads as a
    single frame around the page instead of two strips with a gap.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(RULER_THICKNESS, RULER_THICKNESS)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(_TV['panel_bg']))
        p.setPen(QPen(QColor(_TV['border']), 1))
        w, h = self.width(), self.height()
        p.drawLine(0, h - 1, w - 1, h - 1)     # meets the top ruler's underline
        p.drawLine(w - 1, 0, w - 1, h - 1)     # meets the left ruler's edge
        p.end()


class RulerBar(QWidget):
    """One ruler. `horizontal` picks the top bar or the left one.

    It knows nothing about pages: the view hands it where the sheet starts on
    screen and how many pixels a millimetre is, and it draws from that.
    """

    # axis ("h" or "v") and where it sits, in the page canvas's pixels.
    guide_previewed = pyqtSignal(str, float, bool)   # True = Shift: every page
    guide_dropped   = pyqtSignal(str, float, bool)
    clear_requested = pyqtSignal(bool)    # True = every page, False = this one

    def __init__(self, horizontal=True, parent=None):
        super().__init__(parent)
        self._horizontal = horizontal
        self._origin_px  = 0.0    # where the page's edge sits, in view pixels
        self._px_per_mm  = 0.0    # 0 = nothing measured yet, draw an empty bar
        self._cursor_px  = None   # follows the pointer over the page
        self._dragging   = False
        self.setToolTip(tr("Ziehen: Hilfslinie für diese Seite · "
                           "Umschalt+Ziehen: Hilfslinie für alle Seiten"))
        if horizontal:
            self.setFixedHeight(RULER_THICKNESS)
            self.setCursor(Qt.CursorShape.SplitVCursor)
        else:
            self.setFixedWidth(RULER_THICKNESS)
            self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setMouseTracking(True)

    # ── what the view tells it ───────────────────────────────────────────────

    def set_scale(self, origin_px, px_per_mm):
        if (abs(origin_px - self._origin_px) > 0.01
                or abs(px_per_mm - self._px_per_mm) > 1e-6):
            self._origin_px = float(origin_px)
            self._px_per_mm = float(px_per_mm)
            self.update()

    def set_cursor_px(self, px):
        """Mark where the pointer is over the page, or None to clear it."""
        if px != self._cursor_px:
            self._cursor_px = px
            self.update()

    # ── ticks ────────────────────────────────────────────────────────────────

    def _step_mm(self):
        """A tick spacing that stays legible at any zoom: the finest step from
        the ladder below that still leaves ~6 px between ticks."""
        if self._px_per_mm <= 0:
            return None
        for step in (1, 2, 5, 10, 20, 50, 100, 200, 500):
            if step * self._px_per_mm >= 6:
                return step
        # A very large page at fit zoom can make even 500 mm much smaller
        # than a pixel. Keep spacing the ticks apart instead of iterating over
        # thousands of invisible ticks during every repaint.
        step = 500
        while step * self._px_per_mm < 6:
            step *= 10
        return step

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(_TV['panel_bg']))
        edge = QColor(_TV['border'])
        p.setPen(QPen(edge, 1))
        if self._horizontal:
            p.drawLine(0, self.height() - 1, self.width(), self.height() - 1)
        else:
            p.drawLine(self.width() - 1, 0, self.width() - 1, self.height())

        step = self._step_mm()
        if step is None:
            p.end()
            return

        font = QFont(); font.setPointSize(7)
        p.setFont(font)
        length = self.width() if self._horizontal else self.height()
        ink = QColor(_TV['dim'])
        text = QColor(_TV['text'])

        # Whole steps either side of the page's origin, so 0 lands on the sheet
        # corner and negatives run off to its left and above it.
        first = int(((0 - self._origin_px) / self._px_per_mm) // step) * step
        last  = int(((length - self._origin_px) / self._px_per_mm) // step + 1) * step
        labelled = step * (5 if step * self._px_per_mm < 34 else 1)
        for mm in range(first, last + 1, step):
            pos = self._origin_px + mm * self._px_per_mm
            if pos < -2 or pos > length + 2:
                continue
            major = (mm % labelled == 0)
            size = TICK_MAJOR if major else TICK_MINOR
            p.setPen(QPen(ink, 1))
            if self._horizontal:
                p.drawLine(int(pos), RULER_THICKNESS - size, int(pos), RULER_THICKNESS - 1)
            else:
                p.drawLine(RULER_THICKNESS - size, int(pos), RULER_THICKNESS - 1, int(pos))
            if major:
                p.setPen(QPen(text, 1))
                label = str(mm)
                if self._horizontal:
                    p.drawText(int(pos) + 2, LABEL_BASELINE, label)
                else:
                    # Down the bar rather than across it: a vertical ruler 22 px
                    # wide has no room for "150" written the usual way.
                    p.save()
                    p.translate(LABEL_BASELINE, int(pos) - 2)
                    p.rotate(-90)
                    p.drawText(0, 0, label)
                    p.restore()

        if self._cursor_px is not None:
            p.setPen(QPen(QColor(_TV['acc']), 1))
            c = int(self._cursor_px)
            if self._horizontal:
                p.drawLine(c, 0, c, RULER_THICKNESS)
            else:
                p.drawLine(0, c, RULER_THICKNESS, c)
        p.end()

    # ── pulling a guide out ──────────────────────────────────────────────────
    #
    # Which number matters is the opposite of the obvious one. Dragging *down*
    # from the top ruler leaves a horizontal guide, and where that guide lands
    # is how far down you dragged — the coordinate across the ruler, not along
    # it. Both are reported in the page canvas's own pixels, so the view can
    # place them without knowing which bar they came from.

    def _across(self, event):
        """How far past the ruler the pointer is, in canvas pixels."""
        pos = event.position()
        return float((pos.y() if self._horizontal else pos.x()) - RULER_THICKNESS)

    def _along(self, event):
        """How far along the ruler the pointer is, in canvas pixels."""
        pos = event.position()
        return float(pos.x() if self._horizontal else pos.y())

    def _drag_axis(self):
        """Dragging off the top ruler makes a horizontal guide, and vice versa."""
        return "h" if self._horizontal else "v"

    @staticmethod
    def _shift(event):
        return bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self.guide_previewed.emit(self._drag_axis(), self._across(e), self._shift(e))

    def mouseMoveEvent(self, e):
        if self._dragging:
            self.guide_previewed.emit(self._drag_axis(), self._across(e), self._shift(e))

    def mouseReleaseEvent(self, e):
        if self._dragging and e.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.guide_dropped.emit(self._drag_axis(), self._across(e), self._shift(e))

    def mouseDoubleClickEvent(self, e):
        # Acrobat drops a guide where you double-click a ruler — on the other
        # axis from the one dragging gives you, because there is no drag to
        # take a direction from. Double-clicking the left ruler at 40 mm gives
        # a horizontal line at 40 mm, which is what the number under the
        # pointer says.
        if e.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            axis = "v" if self._horizontal else "h"
            self.guide_dropped.emit(axis, self._along(e), self._shift(e))

    def contextMenuEvent(self, e):
        menu = QMenu(self)
        here = menu.addAction(tr("Hilfslinien dieser Seite entfernen"))
        everywhere = menu.addAction(tr("Alle Hilfslinien entfernen"))
        chosen = menu.exec(e.globalPos())
        if chosen is here:
            self.clear_requested.emit(False)
        elif chosen is everywhere:
            self.clear_requested.emit(True)
