"""The document selector and document pages share a model but occupy different rows."""

from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QStackedWidget, QTabBar, QVBoxLayout, QWidget


class DocumentTabs(QWidget):
    currentChanged = pyqtSignal(int)
    tabCloseRequested = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        strip = QWidget()
        strip.setObjectName("documentTabStrip")
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self._bar = QTabBar()
        self._bar.setObjectName("documentTabBar")
        self._bar.setTabsClosable(True)
        self._bar.setMovable(True)
        self._bar.setExpanding(False)
        self._bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self._bar.setUsesScrollButtons(True)
        row.addWidget(self._bar)
        row.addStretch()
        layout.addWidget(strip)
        self.pages = QStackedWidget()
        self.pages.setObjectName("documentPages")
        layout.addWidget(self.pages, 1)

        self._bar.currentChanged.connect(self._select_page)
        self._bar.tabCloseRequested.connect(self.tabCloseRequested)

    def set_workspace(self, workspace):
        """A main window can put the pages in its preview stack below the strip."""
        self.layout().addWidget(workspace, 1)

    def tabBar(self):
        return self._bar

    def addTab(self, page, title):
        self.pages.addWidget(page)
        # QTabBar selects the first tab during insertion. Finish associating
        # it with its page before publishing the new selection.
        with QSignalBlocker(self._bar):
            index = self._bar.addTab(title)
            self._bar.setTabData(index, page)
        if self._bar.count() == 1:
            self._select_page(index)
        return index

    def removeTab(self, index):
        page = self.widget(index)
        if page is not None:
            self.pages.removeWidget(page)
            self._bar.removeTab(index)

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
