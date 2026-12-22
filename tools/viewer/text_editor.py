"""Controls for editing the text box selected on the document canvas."""
from PyQt6.QtCore import QEvent, Qt, pyqtSignal
from PyQt6.QtWidgets import QDoubleSpinBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QWidget

from tools.i18n import tr
from tools.theme import _TV, _register_themed


class PageTextEditor(QWidget):
    applied = pyqtSignal(str, float)
    cancelled = pyqtSignal()

    def __init__(self, canvas, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self.original = None
        self.original_size = 0.
        self.region = None
        self.setObjectName("pageTextEditor")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        bar = QHBoxLayout(self)
        bar.setContentsMargins(10, 4, 10, 4)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        bar.addWidget(self.status, 1)
        self.size = QDoubleSpinBox()
        self.size.setAccessibleName(tr("Schriftgröße"))
        self.size.setSuffix(" pt")
        self.size.setRange(.01, 2000)
        self.size.setSingleStep(.5)
        self.size.valueChanged.connect(self._sync_controls)
        bar.addWidget(self.size)
        self.apply = QPushButton(tr("Übernehmen"))
        self.cancel = QPushButton(tr("Abbrechen"))
        bar.addWidget(self.cancel)
        bar.addWidget(self.apply)
        self.apply.clicked.connect(self._apply)
        self.cancel.clicked.connect(self.cancelled.emit)

        self.input = QPlainTextEdit(canvas)
        self.input.setObjectName("pageTextInput")
        self.input.setAccessibleName(tr("Text im ausgewählten Bereich"))
        self.input.installEventFilter(self)
        self.input.textChanged.connect(self._sync_controls)
        canvas.repainted.connect(self.place_input)
        _register_themed(self)
        self._apply_theme()
        self.close_field()
        self.hide()

    def _apply_theme(self):
        palette = _TV
        self.setStyleSheet(
            f"QWidget#pageTextEditor{{background:{palette['panel_bg']};"
            f"border-bottom:1px solid {palette['acc']};}}")
        self.input.setStyleSheet(
            f"QPlainTextEdit#pageTextInput{{background:{palette['input_bg']};"
            f"color:{palette['text']};border:2px solid {palette['acc']};"
            "font-family:sans-serif;font-size:13px;padding:3px;"
            f"selection-color:{palette['text']};selection-background-color:{palette['sel_bg']};}}")

    def message(self, text):
        self.status.setText(text)

    def open_field(self, index, info):
        self.region = index
        self.original = info["text"]
        self.size.setValue(info["size"])
        self.original_size = self.size.value()
        self.input.setPlainText(self.original)
        self.input.document().setUndoRedoEnabled(True)
        self.input.show()
        self.apply.show()
        self.cancel.show()
        self.size.show()
        self.set_busy(False)
        self.place_input()
        self.input.setFocus()
        self.input.selectAll()

    def close_field(self):
        self.region = self.original = None
        self.input.hide()
        self.apply.hide()
        self.cancel.hide()
        self.size.hide()

    def place_input(self):
        if self.region is None:
            return
        box = self.canvas.text_region_rect(self.region)
        if box is None:
            return
        # The field remains upright on a rotated page and has enough room
        # for the caret and scrolling even when the box itself is tiny.
        visible = self.canvas.rect().adjusted(6, 6, -6, -6)
        width = min(visible.width(), max(220, round(box.width()) + 12))
        height = min(visible.height(), max(66, min(180, round(box.height()) + 38)))
        if min(width, height) <= 0:
            return
        x = max(visible.left(), min(round(box.left()), visible.right() - width + 1))
        y = max(visible.top(), min(round(box.top()), visible.bottom() - height + 1))
        self.input.setGeometry(x, y, width, height)
        self.input.raise_()

    def has_draft(self):
        return (self.region is not None and
                (self.input.toPlainText() != self.original or self.size.value() != self.original_size))

    def _sync_controls(self):
        self.apply.setEnabled(not self.input.isReadOnly() and self.has_draft())

    def set_busy(self, busy):
        self.input.setReadOnly(busy)
        self.size.setEnabled(not busy)
        self.cancel.setEnabled(not busy)
        self._sync_controls()

    def _apply(self):
        if self.apply.isEnabled():
            self.applied.emit(self.input.toPlainText(), self.size.value())

    def eventFilter(self, obj, event):
        if obj is self.input and event.type() == QEvent.Type.KeyPress:
            if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                self._apply()
                return True
        return super().eventFilter(obj, event)
