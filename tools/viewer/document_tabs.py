"""The document selector and document pages share a model but occupy different rows."""

from PyQt6.QtCore import (QEasingCurve, QEvent, QPointF, QRectF, QSignalBlocker, Qt,
                          QVariantAnimation, pyqtSignal)
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (QHBoxLayout, QPushButton, QSizePolicy, QStackedWidget,
                             QStyle, QTabBar, QToolButton, QVBoxLayout, QWidget)
from tools.i18n import tr
from tools.theme import _TV


class _DocumentTabBar(QTabBar):
    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            index = self.tabAt(event.position().toPoint())
            if index >= 0:
                self.tabCloseRequested.emit(index)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _TabDropPreview(QWidget):
    """Paint the prospective tab above the strip without changing its layout."""

    def __init__(self, strip):
        super().__init__(strip)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self._motion = QVariantAnimation(self)
        self._motion.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._motion.valueChanged.connect(self._redraw)
        self._motion.finished.connect(self._finish)
        self._opacity = 0.0
        self._dock = None
        self.hide()

    def follow(self, x, marker, label):
        if self._dock is not None:
            self.reset()
        self.setGeometry(self.parentWidget().rect())
        self._x, self._marker, self._label = x, marker, label
        self.raise_()
        self.show()
        if self._motion.endValue() != 1.0:
            self._animate(1.0, 150)
        self.update()

    def dismiss(self, dock=None):
        if self.isHidden() or (dock is None and self._motion.endValue() == 0.0):
            return
        self._dock = dock
        self._animate(0.0, 220 if dock is not None else 110)

    def reset(self):
        self._motion.stop()
        self._dock = None
        self._opacity = 0.0
        self._motion.setEndValue(0.0)
        self.hide()

    def _animate(self, target, duration):
        self._motion.stop()
        hint = self.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration)
        self._motion.setDuration(min(duration, max(0, hint)))
        self._motion.setStartValue(self._opacity)
        self._motion.setEndValue(target)
        self._motion.start()

    def _redraw(self, opacity):
        self._opacity = opacity
        self.update()

    def _finish(self):
        if self._motion.endValue() == 0.0:
            self.reset()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(self._opacity)
        accent = QColor(_TV["acc"])
        if self._dock is None:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawRoundedRect(QRectF(self._marker - 1, 3, 3, self.height() - 6), 1.5, 1.5)

        font = painter.font()
        font.setPixelSize(12)
        font.setBold(True)
        painter.setFont(font)
        width = min(self.width() - 8,
                    max(114, painter.fontMetrics().horizontalAdvance(self._label) + 32))
        left = max(4.0, min(self._x - width / 2, self.width() - width - 4))
        rect = QRectF(left, 4 + 5 * (1 - self._opacity), width, self.height() - 9)
        if self._dock is not None:
            progress = 1 - self._opacity
            center = rect.center() + (QPointF(self._dock.center()) - rect.center()) * progress
            rect.setWidth(width + (self._dock.width() - width) * progress)
            rect.setHeight(rect.height() + (self._dock.height() - 5 - rect.height()) * progress)
            rect.moveCenter(center)
        painter.setPen(QPen(accent, 1.3))
        painter.setBrush(QColor(_TV["panel_bg"]))
        painter.drawRoundedRect(rect, 7, 7)
        painter.setPen(accent)
        centre = rect.left() + 15
        y = rect.center().y()
        painter.drawLine(QPointF(centre - 3, y), QPointF(centre + 3, y))
        painter.drawLine(QPointF(centre, y - 3), QPointF(centre, y + 3))
        painter.setPen(QColor(_TV["text"]))
        text = painter.fontMetrics().elidedText(
            self._label, Qt.TextElideMode.ElideRight, max(0, int(rect.width() - 32)))
        painter.drawText(rect.adjusted(24, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter, text)


class DocumentTabs(QWidget):
    currentChanged = pyqtSignal(int)
    tabCloseRequested = pyqtSignal(int)
    openRequested = pyqtSignal()

    _OPEN_SLOT = 32

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        strip = QWidget()
        strip.setObjectName("documentTabStrip")
        strip.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        # Reserve a row even before opening the first file. A layout measured
        # with an empty bar otherwise has a zero-height size hint until Qt
        # happens to invalidate the strip again.
        strip.setMinimumHeight(36)
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self._bar = _DocumentTabBar()
        self._bar.setObjectName("documentTabBar")
        self._bar.setTabsClosable(True)
        self._bar.setMovable(True)
        self._bar.setExpanding(False)
        self._bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self._bar.setUsesScrollButtons(True)
        self._bar.setDocumentMode(True)
        row.addWidget(self._bar)
        # Keep the plus reachable at the end of the strip if overflow scrolls
        # the first tab's slot out of view.
        row.addSpacing(self._OPEN_SLOT)
        row.addStretch()
        layout.addWidget(strip)
        self._open_button = QPushButton("+", strip)
        self._open_button.setObjectName("documentTabOpen")
        self._open_button.setFixedSize(26, 26)
        self._open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_button.setAccessibleName(tr("Datei öffnen"))
        self._open_button.setToolTip(tr("Datei öffnen") + "  (Ctrl+O)")
        self._open_button.clicked.connect(self.openRequested)
        self._bar.installEventFilter(self)
        strip.installEventFilter(self)
        self._sync_open_button()
        self._drop_preview = _TabDropPreview(strip)
        self.pages = QStackedWidget()
        self.pages.setObjectName("documentPages")
        layout.addWidget(self.pages, 1)

        self._bar.currentChanged.connect(self._select_page)
        self._bar.tabCloseRequested.connect(self.tabCloseRequested)
        self._bar.tabMoved.connect(self._relayout_first_tab)

    def set_workspace(self, workspace):
        """A main window can put the pages in its preview stack below the strip."""
        self.layout().addWidget(workspace, 1)

    def tabBar(self):
        return self._bar

    def eventFilter(self, obj, event):
        # QTabBar scrolls its rectangles without a signal when an overflow
        # arrow is used. Sync with the new coordinates before it paints.
        if ((obj is self._bar and event.type() == QEvent.Type.Paint)
                or (obj is self._open_button.parentWidget()
                    and event.type() == QEvent.Type.Resize)):
            self._position_open_button()
        return super().eventFilter(obj, event)

    def _relayout_first_tab(self):
        # Qt moves the measured width with the tab. Measure again so the
        # first-position stylesheet margin follows the slot, not the document.
        self._bar.setIconSize(self._bar.iconSize())

    def _sync_open_button(self):
        button = self._open_button
        button.setProperty("emptyStrip", not self.count())
        button.style().unpolish(button)
        button.style().polish(button)
        self._position_open_button()

    def _position_open_button(self):
        button = self._open_button
        strip = button.parentWidget()
        inset = (self._OPEN_SLOT - button.width()) // 2
        x = inset
        if self.count():
            end = self._bar.x() + self._bar.tabRect(0).right() + 1
            left, right = self._visible_tab_bounds()
            slot = end - self._OPEN_SLOT
            x = (slot if left <= slot and end <= right
                 else strip.width() - self._OPEN_SLOT) + inset
        button.move(x, (strip.height() - button.height()) // 2)

    def _visible_tab_bounds(self):
        bar = self._bar
        left = bar.x()
        right = left + bar.width()
        # Overflow arrows can cover parts of the first/last visible tab.
        for button in bar.findChildren(QToolButton):
            if button.isVisible():
                if button.x() < bar.width() / 2:
                    left = max(left, bar.x() + button.geometry().right() + 1)
                else:
                    right = min(right, bar.x() + button.x())
        return min(left, right), right

    def drop_position(self, x):
        """Resolve a strip coordinate against the visible native tab slots."""
        bar = self._bar
        left, right = self._visible_tab_bounds()
        index, marker = self.count(), left
        for i in range(self.count()):
            rect = bar.tabRect(i).translated(bar.x(), 0)
            if i == 0:
                rect.adjust(0, 0, -self._OPEN_SLOT, 0)
            if rect.right() < left:
                continue
            if rect.left() >= right:
                return i, marker
            visible_left = max(left, rect.left())
            visible_right = min(right, rect.right() + 1)
            if x < (visible_left + visible_right) / 2:
                return i, visible_left
            marker = visible_right
        return index, marker

    def show_drop_preview(self, x, label):
        _, marker = self.drop_position(x)
        self._drop_preview.follow(x, marker, label)

    def dismiss_drop_preview(self, page=None):
        index = self.indexOf(page) if page is not None else -1
        dock = (self._bar.tabRect(index).translated(self._bar.pos())
                if index >= 0 else None)
        self._drop_preview.dismiss(dock)

    def addTab(self, page, title, *, index=None):
        self.pages.addWidget(page)
        # QTabBar selects the first tab during insertion. Finish associating
        # it with its page before publishing the new selection.
        with QSignalBlocker(self._bar):
            index = self._bar.insertTab(self.count() if index is None else index, title)
            self._bar.setTabData(index, page)
            close = self._bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if close is not None:
                close.setToolTip(tr("Tab schließen"))
        if self._bar.count() == 1:
            self._sync_open_button()
            self._select_page(index)
        return index

    def removeTab(self, index):
        page = self.widget(index)
        if page is not None:
            self.pages.removeWidget(page)
            self._bar.removeTab(index)
            if not self.count():
                self._sync_open_button()

    def count(self):
        return self._bar.count()

    def widget(self, index):
        # QTabBar moves the data along with the label when a tab is dragged.
        # Keep the document mounted in the preview stack throughout the drag.
        return self._bar.tabData(index)

    def indexOf(self, page):
        return next((i for i in range(self.count()) if self.widget(i) is page), -1)

    def currentIndex(self):
        return self._bar.currentIndex()

    def currentWidget(self):
        return self.widget(self.currentIndex())

    def setCurrentIndex(self, index):
        self._bar.setCurrentIndex(index)

    def setCurrentWidget(self, page):
        self.setCurrentIndex(self.indexOf(page))

    def tabText(self, index):
        return self._bar.tabText(index)

    def setTabText(self, index, text):
        self._bar.setTabText(index, text)

    def setTabToolTip(self, index, text):
        self._bar.setTabToolTip(index, text)

    def _select_page(self, index):
        current = self.widget(index)
        if current is not None:
            self.pages.setCurrentWidget(current)
        self.currentChanged.emit(index)
