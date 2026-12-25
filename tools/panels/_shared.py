"""
Helpers shared by more than one tool panel: the label/field rows, the
preview pane, the paper sizes and the page geometry.
"""
from PyQt6.QtWidgets import (QVBoxLayout, QHBoxLayout, QLabel,
                             QSizePolicy, QWidget, QComboBox, QDoubleSpinBox,
                             QCheckBox, QGridLayout)
from PyQt6.QtCore import Qt, QTimer, QEvent, QLocale, QRect, QSignalBlocker, pyqtSignal
from PyQt6.QtGui import QPainter
from tools.app_state import AppState
from tools.i18n      import tr
from tools.scrollbar import SlimScrollBar
from tools.preview_status import PreviewStatusBar
from tools.render.caches import _revision
from tools.render.images import MAX_RENDER_PX, _SCALE_EPS
from tools.render.queue import _WindowSignals, _render_queue
from tools.leased_render import LeasedWindowTask as _WindowRenderTask
from tools.render.region import covers, region_for_viewport
from tools.viewer.navigation import DocumentNavigation, physical_dpi
from tools.viewer.rulers import GuideHost, GuideSurface, RulerBar, RulerCorner
from tools.viewer.viewport import (ScreenWatcher, anchored_scroll, clamp_scroll,
                                   clamp_zoom, document_track_position, sheet_offset,
                                   sync_document_track, wheel_step)


# The visible-page geometry lives in tools.pagebox so the print path and the
# viewer can use it without importing a panel. These names stay here: every
# tool already imports them from this module.
from tools.pagebox import (  # noqa: E402
    MM_TO_PT, _display_matrix, _inherited_rotate, _mat_mul, _visible_box,
    _visible_size,
)


def compact_number(value, decimals=2, *, locale=None):
    locale = locale if locale is not None else QLocale()
    text = locale.toString(value, 'f', decimals)
    decimal = locale.decimalPoint()
    if decimal in text:
        whole, fraction = text.rsplit(decimal, 1)
        fraction = fraction.rstrip(locale.zeroDigit())
        return whole + decimal + fraction if fraction else whole
    return text


def size_text(width, height):
    return f"{compact_number(width / MM_TO_PT, 0)} × {compact_number(height / MM_TO_PT, 0)} mm"


class CompactSpinBox(QDoubleSpinBox):
    def textFromValue(self, value):
        locale = self.locale()
        if not self.isGroupSeparatorShown():
            locale.setNumberOptions(locale.numberOptions() | QLocale.NumberOption.OmitGroupSeparator)
        return compact_number(value, self.decimals(), locale=locale)


def _paper_sizes_pt():
    """The sizes to offer, keyed by the label shown in a dropdown.

    Built from tools/paper.py, which is the one list the operator edits in
    Einstellungen. This used to be a table of its own with nine entries, so
    the tools reached A0 and had never heard of SRA3 — a job could be printed
    on SRA3 and not cropped to it.
    """
    from tools.paper import label, sizes
    return {label(name): size for name, size in sizes().items()}
LABEL_W = 220   # Feste Label-Breite — passt alle deutschen Bezeichnungen


def row(label_text: str, widget, stretch=1, label_w: int = LABEL_W) -> QHBoxLayout:
    """
    Garantiert sichtbares Label + Eingabefeld.
    setFixedWidth wird von Qt immer respektiert — kein Abschneiden.
    label_w kann verkleinert werden, wenn die Beschriftungen kurz sind (z.B. in
    schmalen Tool-Seitenleisten), damit das Eingabefeld nicht eingequetscht wird.
    """
    h = QHBoxLayout()
    h.setSpacing(12)
    lbl = QLabel(label_text)
    lbl.setWordWrap(True)
    lbl.setFixedWidth(label_w)
    lbl.setObjectName("dimLabel")
    h.addWidget(lbl)
    h.addWidget(widget, stretch)
    return h


# ══════════════════════════════════════════════════════════════════════════════
# SHARED PREVIEW PANE
# ══════════════════════════════════════════════════════════════════════════════
class PreviewPageBar(SlimScrollBar):
    """The page or sheet a panel is showing, with a tool-specific accessible
    name. Not shown itself: the pane folds it into its one document track."""

    def __init__(self, label, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        self.setRange(0, 0)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(tr(label))


class _SheetLabel(GuideSurface, QLabel):
    """A QLabel that shows its pixmap where the pane has scrolled the sheet to,
    rather than centred and clipped."""

    guide_moved = pyqtSignal(str, int, float, bool)

    def __init__(self, pane):
        super().__init__()
        self._pane = pane
        self._init_guides()

    def paintEvent(self, event):
        pixmap = self.pixmap()
        if pixmap.isNull():
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.drawPixmap(*self._pane.pixmap_position(), pixmap)
        self._paint_guides(painter)
        painter.end()

    def mousePressEvent(self, event):
        if not (event.button() == Qt.MouseButton.LeftButton
                and self._grab_guide(event.position().toPoint())):
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        point = event.position().toPoint()
        if self._move_guide(point):
            return
        self._hover_guide(point)
        guide = self._guide_at(point)
        if guide is None:
            self.unsetCursor()
        else:
            self.setCursor(self._guide_shape(guide))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if not (event.button() == Qt.MouseButton.LeftButton and self._release_guide()):
            super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self._hover_guide(None)
        super().leaveEvent(event)


class PreviewPane(GuideHost, QWidget):
    """Reusable preview area shared by tools that show a rendered PDF page
    (Crop, N-Up, …). Owns the preview label, the zoom controls + state, the
    Ctrl+wheel zoom and panning, and the refresh wiring (page change / new PDF / on show /
    on resize) — so every tool gets identical preview behaviour and a fix lands
    in one place instead of being copy-pasted per panel.

    The owning panel supplies a single render callback:
        render_fn(avail_w:int, avail_h:int, zoom:float) -> (QPixmap | None, str)
    Return (pixmap, info_text) to display a page, or (None, message) to show a
    text placeholder (e.g. "no PDF open"). Exceptions are caught and shown.

    A callback that draws a sheet asks begin_sheet() which part of it to
    allocate and places source pages with draw_page(). Zoom is then unbounded by
    the bitmap size, and pages are re-rendered at the exact scale on screen.
    """
    def __init__(self, render_fn, parent=None, page_step=None, *, rulers=False,
                 guide_page=None):
        super().__init__(parent)
        self._render_fn = render_fn
        self._page_step = page_step
        self._guide_page = guide_page   # names the page the cyan guides belong to
        self.zoom = 1.0
        self._physical_size_mode = False
        self._screen = ScreenWatcher(self, self._screen_changed)
        self._scroll_x = self._scroll_y = 0.0
        self._sheet_px = None       # whole sheet on screen, in pixels
        self._pm_rect = None        # the part of it held by the label's pixmap
        self._window = None         # visible part plus margin, sheet pixels
        self._window_sheet = None
        self._shown_page = 0
        self._want_bottom = False
        self._details = {}          # key -> [task, image]
        self._used_details = set()
        self._detail_signals = _WindowSignals()
        self._detail_signals.ready.connect(self._detail_ready)
        self._rendering = False
        self.sheet_size_pt = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.label = _SheetLabel(self)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        # A QLabel showing a pixmap reports that pixmap as its minimum size, and
        # that closed a loop that ate the preview: a render wider than the pane
        # grew the label, which grew the pane, whose resizeEvent refreshed the
        # preview with more room, which produced a wider render again. Typing one
        # margin into Crop was enough to start it — the pixmap covers the ghost
        # of the original page, which is by definition larger than the cropped
        # one — and it ran until the preview was thousands of pixels across and
        # nothing of it was on screen. Measured from an 889x761 label and a
        # 526x745 render: 2638x3729 and 3958x5597 within thirty event loops.
        #
        # The pixmap must not get a say in how big the label is. It is clipped
        # to the space there is, which is also what zooming past the pane should
        # do.
        self.label.setMinimumSize(1, 1)
        self.label.setMouseTracking(True)
        self.label.installEventFilter(self)
        # Laid over the sheet: a bar that took layout space would change the fit
        # it appeared because of.
        self._hbar = SlimScrollBar(Qt.Orientation.Horizontal, self.label)
        self._hbar.setCursor(Qt.CursorShape.ArrowCursor)
        self._hbar.hide()
        self._hbar.valueChanged.connect(lambda x: self._set_scroll(x, self._scroll_y))
        # The viewer's vertical track: every page, and the height of each.
        self._vbar = SlimScrollBar(Qt.Orientation.Vertical)
        self._vbar.setRange(0, 0)
        self._vbar.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._v_slot = 1
        self._vbar.valueChanged.connect(self._on_track)
        self._page_row = QHBoxLayout()
        self._page_row.setContentsMargins(0, 0, 0, 0)
        self._page_row.setSpacing(0)
        self.navigation = DocumentNavigation()
        if rulers:
            area = QWidget()
            grid = QGridLayout(area)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(0)
            self._ruler_corner = RulerCorner()
            self._ruler_top = RulerBar()
            self._ruler_left = RulerBar(horizontal=False)
            grid.addWidget(self._ruler_corner, 0, 0)
            grid.addWidget(self._ruler_top, 0, 1)
            grid.addWidget(self._ruler_left, 1, 0)
            grid.addWidget(self.label, 1, 1)
            self._ruler_corner.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._init_guide_host()
            self.label.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            self.navigation.rulers.setToolTip(tr("Lineale"))
            self.navigation.rulers.setAccessibleName(tr("Lineale"))
            self.navigation.rulers.toggled.connect(self._set_rulers_visible)
            self._page_row.addWidget(area, 1)
            self.navigation.rulers.setChecked(True)
        else:
            self._page_row.addWidget(self.label, 1)
            self.navigation.rulers.hide()
        self.navigation.crop.hide()
        self.navigation.previous.clicked.connect(lambda: self._move_page(-1))
        self.navigation.next.clicked.connect(lambda: self._move_page(1))
        self.navigation.page.page_requested.connect(self._jump_page)
        self.navigation.zoom_out.clicked.connect(lambda: self._set_zoom(self.zoom / 1.25))
        self.navigation.zoom_in.clicked.connect(lambda: self._set_zoom(self.zoom * 1.25))
        self.navigation.actual.clicked.connect(self.zoom_actual_size)
        self._page_bar = None
        self._page_row.addWidget(self._vbar)
        self._page_row.addWidget(self.navigation)
        outer.addLayout(self._page_row, 1)

        self.status = PreviewStatusBar()
        self._status_layout = self.status.row
        self.info = self.status.add_label()
        outer.addWidget(self.status)

        # Refresh whenever the active page or document changes.
        AppState.get().current_page_changed.connect(lambda *_: self.refresh())
        AppState.get().pdf_changed.connect(lambda *_: self.refresh())
        QTimer.singleShot(400, self.refresh)

    def add_navigation(self, bar, status=None):
        """Drive the document track and navigation column from `bar`."""
        self._page_bar = bar
        self.navigation.page.setAccessibleName(bar.accessibleName())
        bar.setParent(self)
        bar.hide()
        bar.valueChanged.connect(self._sync_navigation)
        self._sync_navigation()
        if status is not None:
            self._status_layout.insertWidget(0, status)

    def _sync_navigation(self, *_):
        if self._page_bar is not None:
            total = self._page_bar.property("page_total") or 0
            self.navigation.set_document(self._page_bar.value() + 1 if total else 0, total)
            self._sync_track()

    def set_page_total(self, total):
        if self._page_bar is not None:
            self._page_bar.setProperty("page_total", total)
            self._sync_navigation()

    def _move_page(self, direction):
        if self._page_bar is not None:
            self._page_bar.setValue(self._page_bar.value() + direction)

    def _jump_page(self, page):
        if self._page_bar is not None:
            self._page_bar.setValue(max(0, min(self._page_bar.maximum(), page - 1)))

    def _set_zoom(self, z, anchor=None):
        self._physical_size_mode = False
        self._unwatch_screen()
        old = self.zoom
        self.zoom = clamp_zoom(z)
        if self._sheet_px is not None:
            ratio = self.zoom / old
            (width, height), view = self._sheet_px, self.label.size()
            x, y = ((anchor.x(), anchor.y()) if anchor is not None
                    else (view.width() / 2, view.height() / 2))
            self._scroll_x = anchored_scroll(width, width * ratio, view.width(),
                                             self._scroll_x, x)
            self._scroll_y = anchored_scroll(height, height * ratio, view.height(),
                                             self._scroll_y, y)
        self.navigation.zoom.setText(f"{int(self.zoom * 100)}%")
        self.refresh()

    def zoom_fit(self):
        self._scroll_x = self._scroll_y = 0.0
        self._set_zoom(1.0)

    def zoom_actual_size(self):
        # In the viewer 100% means physical paper size, not fit-to-window.
        # The tool draws an output sheet, so its render callback supplies the
        # sheet's fit scale to page_scale() when geometry becomes available.
        self._physical_size_mode = True
        self._scroll_x = self._scroll_y = 0.0
        self.navigation.zoom.setText("100%")
        self._watch_screen()
        self.refresh()

    def page_scale(self, fit_scale, zoom):
        """Pixels per PDF point, including a true-size sheet on this monitor.

        The percentage shown is relative to physical size, as in the viewer.
        """
        dpi = physical_dpi(self)
        if dpi is None or fit_scale <= 0:
            return fit_scale * zoom
        scale = fit_scale * zoom
        if self._physical_size_mode:
            scale = dpi / 72.0
            self.zoom = scale / fit_scale
        self.navigation.zoom.setText(f"{round(scale * 72.0 / dpi * 100)}%")
        return scale

    def _screen_changed(self):
        if self._physical_size_mode:
            self.refresh()

    def _watch_screen(self):
        self._screen.watch()

    def _unwatch_screen(self):
        self._screen.unwatch()

    # ── the sheet on screen ──────────────────────────────────────────────────

    def begin_sheet(self, width, height):
        """Declare a sheet of `width` x `height` pixels and return the QRect of
        it to draw: all of it, or only the window on screen once the whole would
        be too large a bitmap — the same limit the viewer works to."""
        page = self._page_bar.value() if self._page_bar is not None else 0
        if page != self._shown_page:
            self._shown_page = page
            self._scroll_x = 0.0
            self._scroll_y = float(height) if self._want_bottom else 0.0
            self._want_bottom = False
        self._sheet_px = (width, height)
        view = self.label.width(), self.label.height()
        self._scroll_x = clamp_scroll(self._scroll_x, width, view[0])
        self._scroll_y = clamp_scroll(self._scroll_y, height, view[1])
        # Kept while it still covers the view, so a finished detail render does
        # not move the window and invalidate every other one.
        if self._window_sheet != self._sheet_px or not self._window_covers():
            self._window = region_for_viewport(width, height, *view,
                                               self._scroll_x, self._scroll_y)
            self._window_sheet = self._sheet_px
        self._pm_rect = (QRect(0, 0, width, height)
                         if max(width, height) <= MAX_RENDER_PX else QRect(*self._window))
        return self._pm_rect

    def _window_covers(self):
        return covers(self._window, *self._sheet_px, self.label.width(),
                      self.label.height(), self._scroll_x, self._scroll_y)

    def draw_page(self, painter, source, target, image):
        """Draw a source page at `target` (sheet pixels) from `image`, and over
        it the visible part rendered at exactly this size if `image` is too
        coarse to be shown that large."""
        painter.drawImage(target, image)
        width, height = round(target.width()), round(target.height())
        if (self._window is None or (image.width() >= width * (1 - _SCALE_EPS)
                                     and image.height() >= height * (1 - _SCALE_EPS))):
            return
        left, top = round(target.x()), round(target.y())
        visible = QRect(*self._window).intersected(QRect(left, top, width, height))
        if visible.isEmpty():
            return
        box = (visible.x() - left, visible.y() - top, visible.width(), visible.height())
        key = (_revision(source[0]), *source, width, height, *box)
        self._used_details.add(key)
        entry = self._details.get(key)
        if entry is None:
            task = _WindowRenderTask(key, *source, (width, height), box,
                                     self._detail_signals)
            self._details[key] = [task, None]
            _render_queue.submit(task, 0)
        elif entry[1] is not None:
            painter.drawImage(visible.topLeft(), entry[1])

    def _detail_ready(self, key, image):
        if key in self._details:
            self._details[key][1] = image
            self.refresh()

    def _drop_details(self, keep=()):
        for key in [key for key in self._details if key not in keep]:
            self._details.pop(key)[0].cancel()

    def _sheet_origin(self, width, height):
        return (int(sheet_offset(width, self.label.width(), self._scroll_x)),
                int(sheet_offset(height, self.label.height(), self._scroll_y)))

    def pixmap_position(self):
        """Where the label paints its pixmap."""
        if self._sheet_px is None:
            pixmap = self.label.pixmap()
            return ((self.label.width() - pixmap.width()) // 2,
                    (self.label.height() - pixmap.height()) // 2)
        x, y = self._sheet_origin(*self._sheet_px)
        return x + self._pm_rect.x(), y + self._pm_rect.y()

    def _sync_scrollbars(self):
        width = self._sheet_px[0] if self._sheet_px is not None else 0
        view_w, view_h = self.label.width(), self.label.height()
        maximum = max(0, width - view_w)
        with QSignalBlocker(self._hbar):
            self._hbar.setRange(0, int(maximum))
            self._hbar.setPageStep(max(1, int(view_w * 0.9)))
            self._hbar.setSingleStep(max(16, int(view_w * 0.08)))
            self._hbar.setValue(int(round(self._scroll_x)))
        self._hbar.setVisible(maximum > 1)
        self._hbar.setGeometry(0, view_h - self._hbar.height(), view_w, self._hbar.height())
        self._sync_track()

    def _pages(self):
        return (self._page_bar.property("page_total") or 0) if self._page_bar else 0

    def _sync_track(self):
        height = self._sheet_px[1] if self._sheet_px is not None else 0
        page = self._page_bar.value() if self._page_bar is not None else 0
        self._v_slot = sync_document_track(
            self._vbar, page, max(1, self._pages()), self.label.height(),
            height - self.label.height(), self._scroll_y)
        if self._page_bar is not None:
            self._vbar.setAccessibleName(self._page_bar.accessibleName())

    def _on_track(self, value):
        pages = max(1, self._pages())
        page, offset = document_track_position(
            self._vbar, value, self._v_slot, pages, self.label.height())
        if self._page_bar is not None and page != self._page_bar.value():
            self._shown_page = page      # keeps begin_sheet from going to its top
            self._scroll_x, self._scroll_y = 0.0, offset
            self._page_bar.setValue(page)
        elif abs(self._scroll_y - offset) >= 0.5:
            self._set_scroll(self._scroll_x, offset)

    def _set_scroll(self, x, y):
        if self._sheet_px is None:
            return
        width, height = self._sheet_px
        self._scroll_x = clamp_scroll(x, width, self.label.width())
        self._scroll_y = clamp_scroll(y, height, self.label.height())
        partial = self._details or self._pm_rect.size() != QRect(0, 0, width, height).size()
        if partial and not self._window_covers():
            self.refresh()
            return
        self.label.update()
        self._sync_scrollbars()
        self._sync_rulers()

    def refresh(self):
        if not self._render_fn or self._rendering:
            return
        # Only render when this tool is actually on screen. The pane subscribes
        # to current_page_changed, which fires on every page turn in the viewer —
        # rendering a hidden preview there would run pdfium on the GUI thread
        # (under _pdfium_lock) on every scroll, starving the viewer's background
        # pre-render and making scrolling stutter. showEvent refreshes it when
        # the tool is opened, so it's always up to date when visible.
        try:
            if not self.isVisible():
                return
            avail_w = max(100, self.label.width()  - 16)
            avail_h = max(100, self.label.height() - 16)
        except RuntimeError:
            # Underlying C++ widget already destroyed (window closing while a
            # queued refresh or an AppState signal is still in flight).
            return
        # Not re-entrant: setting the pixmap can lay the pane out again, and a
        # layout pass that comes back round here would render on top of itself.
        self._rendering = True
        self.sheet_size_pt = None
        self._sheet_px = self._pm_rect = None
        self._used_details = set()
        try:
            pm, info = self._render_fn(avail_w, avail_h, self.zoom)
        except Exception as ex:
            message = tr('Vorschau: {p0}').format(p0=ex)
            self.label.setText(message)
            self.info.setText(message)
            self._sync_scrollbars()
            self._sync_rulers()
            return
        finally:
            self._rendering = False
        if pm is None:
            self.label.setText(info or "")
            self.info.setText("")
        else:
            self.label.setPixmap(pm)
            self.info.setText(info or "")
        self._drop_details(keep=self._used_details)
        self.label.update()
        self._sync_scrollbars()
        self._sync_rulers()

    def _set_rulers_visible(self, visible):
        for ruler in (self._ruler_corner, self._ruler_top, self._ruler_left):
            ruler.setVisible(visible)
        self.refresh()

    def _sync_rulers(self):
        if self.navigation.rulers.isHidden():
            return
        sheet = self._sheet_on_screen()
        if sheet is None:
            self._ruler_top.set_scale(0, 0)
            self._ruler_left.set_scale(0, 0)
        else:
            x, y, px_per_pt = sheet
            self._ruler_top.set_scale(x, px_per_pt * MM_TO_PT)
            self._ruler_left.set_scale(y, px_per_pt * MM_TO_PT)
        self._show_guides(sheet)

    def _sheet_on_screen(self):
        """Measured on the drawn sheet, including any N-Up stock and added
        margins; the pixmap may hold only a window of a deeply zoomed one."""
        pixmap = self.label.pixmap()
        if pixmap.isNull() or self.sheet_size_pt is None:
            return None
        width, height = self._sheet_px or (pixmap.width(), pixmap.height())
        return (*self._sheet_origin(width, height), width / self.sheet_size_pt[0])

    def history(self, redo=False):
        """Undo or redo the last change to this document's guides."""
        if self._guides is not None:
            stack = self._guide_stack()
            (stack.redo if redo else stack.undo)()

    def history_state(self):
        if self._guides is None:
            return False, False
        stack = self._guide_stack()
        return stack.canUndo(), stack.canRedo()

    def _guide_surface(self):
        return self.label

    def _guide_key(self):
        if self._guide_page is not None:
            page = self._guide_page()
        else:
            page = self._page_bar.value() if self._page_bar is not None else 0
        # A source page can appear in more than one open document. Guides and
        # their undo histories belong to the document that displays it.
        return self._document_key(), page

    def _document_guide_keys(self):
        document = self._document_key()
        return tuple(key for key in self._guides if key[0] == document)

    def _document_key(self):
        return AppState.get().current_pdf

    def _sheet_size(self):
        return self.sheet_size_pt

    def _rulers_shown(self):
        return not self._ruler_top.isHidden()

    def showEvent(self, event):
        super().showEvent(event)
        if self._physical_size_mode:
            self._watch_screen()
        self.refresh()

    def hideEvent(self, event):
        self._drop_details()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._drop_details()
        self._unwatch_screen()
        super().closeEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(50, self.refresh)

    def eventFilter(self, obj, event):
        if obj is self.label and hasattr(self, "_ruler_top") and not self._ruler_top.isHidden():
            if event.type() == QEvent.Type.MouseMove:
                self._ruler_top.set_cursor_px(event.position().x())
                self._ruler_left.set_cursor_px(event.position().y())
            elif event.type() == QEvent.Type.Leave:
                self._ruler_top.set_cursor_px(None)
                self._ruler_left.set_cursor_px(None)
        if obj is self.label and event.type() == QEvent.Type.Wheel and self._wheel(event):
            return True
        return super().eventFilter(obj, event)

    def _wheel(self, event):
        """The viewer's wheel: Ctrl zooms about the pointer, Shift pans across,
        and plain scrolls down the sheet before it turns the page."""
        dy = event.angleDelta().y()
        dx = event.angleDelta().x()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if not dy:
                return True     # sideways only, or the end of a gesture
            step = 1.15 if dy > 0 else (1 / 1.15)
            self._set_zoom(self.zoom * step, event.position())
            return True
        if not (dy or dx):
            return False
        width, height = self._sheet_px or (0, 0)
        view_w, view_h = self.label.width(), self.label.height()
        direction = -1 if (dy or dx) > 0 else 1
        if not dy and width <= view_w:
            return False
        if not dy or (event.modifiers() & Qt.KeyboardModifier.ShiftModifier and width > view_w):
            self._set_scroll(self._scroll_x + direction * wheel_step(view_w), self._scroll_y)
            return True
        room = self._scroll_y if direction < 0 else height - view_h - self._scroll_y
        if room > 0.5:
            self._set_scroll(self._scroll_x, self._scroll_y + direction * wheel_step(view_h))
            return True
        if self._page_step is None:
            return False
        self._want_bottom = direction < 0
        self._page_step(direction)
        self._want_bottom = False
        return True


class PaperFormatSelector(QWidget):
    """A paper-size dropdown, with a width x height row that appears when the
    user picks "Benutzerdefiniert (mm)".

    Crop/Scale had this and N-Up did not, so the same choice was offered in one
    tool and not the other. One widget now, and the paper list comes from
    tools/paper.py so both offer the same formats — and the same ones the
    print dialog offers, edited in one place in Einstellungen.

    `before` and `after` are entries that are not paper — "— Kein —", "Wie
    Quellseite × Raster" — placed at either end of the list. target_size_pt()
    returns None when one of them is selected, and special() says which, so the
    panel can do whatever that entry means.

    Querformat belongs here rather than beside it: the orientation is part of
    which sheet you asked for, so target_size_pt() answers with it applied and
    no caller has to remember to swap. It is disabled for the entries that are
    not paper, where there is nothing to turn.
    """

    changed = pyqtSignal()
    dimensions_edited = pyqtSignal()

    def __init__(self, before=(), after=(), width_mm=210.0, height_mm=297.0,
                 parent=None, *, always_show_dimensions=False):
        super().__init__(parent)
        self._before = list(before)
        self._after = list(after)
        self._custom = tr("Benutzerdefiniert (mm)")
        self._always_show_dimensions = always_show_dimensions

        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(4)

        self.combo = QComboBox()
        self.combo.addItems(self._before)
        self._offered = _paper_sizes_pt()
        for name, size in self._offered.items():
            self.combo.addItem(name, size)
        self.combo.addItem(self._custom)
        self.combo.addItems(self._after)
        self.combo.currentIndexChanged.connect(self._on_combo)
        box.addWidget(self.combo)

        def spin(value):
            s = CompactSpinBox()
            s.setDecimals(0 if always_show_dimensions else 1)
            s.setRange(1 if always_show_dimensions else 10, 2000)
            s.setSuffix(" mm")
            s.setFixedWidth(90)
            s.setValue(value)                     # set BEFORE connecting
            signal = self.dimensions_edited if always_show_dimensions else self.changed
            s.valueChanged.connect(lambda _: signal.emit())
            return s

        self.width_mm = spin(width_mm)
        self.height_mm = spin(height_mm)
        self._w_lbl = QLabel(tr("B")); self._w_lbl.setObjectName("dimLabel")
        self._h_lbl = QLabel(tr("H")); self._h_lbl.setObjectName("dimLabel")
        for label, field, name in ((self._w_lbl, self.width_mm, tr("Breite")),
                                   (self._h_lbl, self.height_mm, tr("Höhe"))):
            label.setBuddy(field)
            field.setAccessibleName(name)
        row = QHBoxLayout(); row.setSpacing(4)
        row.addWidget(self._w_lbl); row.addWidget(self.width_mm)
        row.addWidget(self._h_lbl); row.addWidget(self.height_mm)
        row.addStretch()
        box.addLayout(row)

        self.landscape = QCheckBox(tr("Querformat"))
        self.landscape.toggled.connect(self._orientation_changed)
        box.addWidget(self.landscape)

        self._sync_custom_row()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_papers()

    def _refresh_papers(self):
        """Offer what Einstellungen says now, keeping the selected size."""
        papers = _paper_sizes_pt()
        if papers == self._offered:
            return
        self._offered = papers
        selected = self.combo.currentText()
        with QSignalBlocker(self.combo):
            for index in reversed(range(len(self._before), self.combo.findText(self._custom))):
                if self.combo.itemText(index) != selected:
                    self.combo.removeItem(index)
            # Only the selected paper can be left. Put the others around it,
            # and it stays offered while in use even when it is on no list.
            names = list(papers)
            split = names.index(selected) if selected in papers else 0
            for offset, name in enumerate(names[:split]):
                self.combo.insertItem(len(self._before) + offset, name, papers[name])
            for name in names[split:]:
                if name != selected:
                    self.combo.insertItem(self.combo.findText(self._custom), name, papers[name])

    # ── what is selected ─────────────────────────────────────────────────────

    def current_text(self):
        return self.combo.currentText()

    def is_custom(self):
        return self.combo.currentText() == self._custom

    def special(self):
        """The selected non-paper entry, or None when a size is selected."""
        txt = self.combo.currentText()
        return txt if txt in self._before or txt in self._after else None

    def target_size_pt(self):
        """(width, height) in points with Querformat applied, or None when a
        non-paper entry is chosen."""
        if self.is_custom():
            size = (self.width_mm.value() * MM_TO_PT,
                    self.height_mm.value() * MM_TO_PT)
        else:
            # The size this entry was offered with. Looking the label up again
            # found nothing once the paper had been hidden or removed in
            # Einstellungen, and the job silently kept its old size.
            size = self.combo.currentData()
        if size is None:
            return None
        w, h = size
        # The always-visible editors show the displayed axes, even in custom
        # landscape. The other selectors keep their unrotated custom fields.
        swap = self.landscape.isChecked() and not (self.is_custom() and self._always_show_dimensions)
        return (h, w) if swap else (w, h)

    # ── driving it ───────────────────────────────────────────────────────────

    def set_format(self, text):
        """Pick a format by its label, or by its bare name.

        setCurrentText does nothing at all when the string is not in the list,
        so a label that changed shape left every caller silently on whatever
        was selected before — the size check downstream then had nothing to
        check against and passed. Matching the name as well means the label
        can be rewritten without taking callers with it.
        """
        idx = self.combo.findText(text)
        if idx < 0:
            for i in range(self.combo.count()):
                entry = self.combo.itemText(i)
                if entry == text or entry.split("  (")[0] == text:
                    idx = i
                    break
        if idx >= 0:
            self.combo.setCurrentIndex(idx)

    def set_custom_size(self, width_mm, height_mm):
        with QSignalBlocker(self.width_mm), QSignalBlocker(self.height_mm):
            self.width_mm.setValue(width_mm)
            self.height_mm.setValue(height_mm)
        self.changed.emit()

    def _orientation_changed(self):
        if self._always_show_dimensions and self.is_custom():
            self.set_custom_size(self.height_mm.value(), self.width_mm.value())
        else:
            self.changed.emit()

    def reset(self):
        """Back to the first entry, without telling anyone."""
        self.combo.blockSignals(True)
        self.combo.setCurrentIndex(0)
        self.combo.blockSignals(False)
        self._sync_custom_row()

    def _on_combo(self, _idx):
        self._sync_custom_row()
        self.changed.emit()

    def _sync_custom_row(self):
        show = self._always_show_dimensions or self.is_custom()
        for w in (self.width_mm, self.height_mm, self._w_lbl, self._h_lbl):
            w.setVisible(show)
        # Nothing to turn when the entry is not a sheet.
        self.landscape.setEnabled(self.special() is None)
