"""Controls for editing the text box selected on the document canvas."""
from PyQt6.QtCore import QEvent, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QTextCharFormat, QTextFormat
from PyQt6.QtWidgets import (
    QComboBox, QDoubleSpinBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QVBoxLayout, QWidget,
)

from tools.i18n import tr
from tools.theme import _TV, _register_themed


_SOURCE_RUN = QTextFormat.Property.UserProperty.value


class PageTextEditor(QWidget):
    applied = pyqtSignal(str, float, list)
    cancelled = pyqtSignal()

    def __init__(self, canvas, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self.original = None
        self.original_size = 0.
        self.region = None
        self.setObjectName("pageTextEditor")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.family = QComboBox()
        self.family.setAccessibleName(tr("Schriftart"))
        self.family.setPlaceholderText(tr("Gemischt"))
        self.family.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.family.setMinimumContentsLength(6)
        self.family.setMaximumWidth(320)
        self.family.currentIndexChanged.connect(self._change_family)
        bar.addWidget(self.family, 1)
        self.bold = QPushButton(tr("F"))
        self.italic = QPushButton(tr("K"))
        for button, label in ((self.bold, tr("Fett")), (self.italic, tr("Kursiv"))):
            button.setObjectName("textStyle")
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.setCheckable(True)
            button.setFixedWidth(36)
            button.clicked.connect(self._change_style)
            bar.addWidget(button)
        self.bold.setStyleSheet("font-weight:bold;")
        self.italic.setStyleSheet("font-style:italic;")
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

        self.controls = (self.family, self.bold, self.italic, self.size, self.cancel, self.apply)
        self.input = QPlainTextEdit(canvas)
        self.input.setObjectName("pageTextInput")
        self.input.setAccessibleName(tr("Text im ausgewählten Bereich"))
        self.input.installEventFilter(self)
        self.input.textChanged.connect(self._sync_controls)
        self.input.selectionChanged.connect(self._sync_format)
        self.input.cursorPositionChanged.connect(self._sync_format)
        canvas.repainted.connect(self.place_input)
        _register_themed(self)
        self._apply_theme()
        self.close_field()
        self.hide()

    def _apply_theme(self):
        palette = _TV
        self.setStyleSheet(
            f"QWidget#pageTextEditor{{background:{palette['panel_bg']};"
            f"border-bottom:1px solid {palette['acc']};}}"
            "QPushButton#textStyle{padding:0;min-height:30px;border-radius:4px;"
            f"color:{palette['text']};border:1px solid {palette['panel_bg']};}}"
            f"QPushButton#textStyle:hover{{border-color:{palette['acc']};}}"
            f"QPushButton#textStyle:checked{{background:{palette['sel_bg']};"
            f"border-color:{palette['acc']};}}")
        self.input.setStyleSheet(
            f"QPlainTextEdit#pageTextInput{{background:{palette['input_bg']};"
            f"color:{palette['text']};border:2px solid {palette['acc']};"
            "font-family:sans-serif;font-size:13px;padding:3px;"
            f"selection-color:{palette['text']};selection-background-color:{palette['sel_bg']};}}")

    def message(self, text):
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def open_field(self, index, info, families):
        self.original = info["text"]
        self.size.setValue(info["size"])
        self.original_size = self.size.value()
        with QSignalBlocker(self.family):
            self.family.clear()
            self.family.addItems(families)
        with QSignalBlocker(self.input):
            self.input.setUndoRedoEnabled(False)
            self.input.clear()
            cursor = self.input.textCursor()
            for source, (text, family, bold, italic) in enumerate(info["runs"]):
                fmt = QTextCharFormat()
                # Track the PDF run across insertions and selections so changing
                # weight leaves its colour, size and embedded face available.
                fmt.setProperty(_SOURCE_RUN, source)
                fmt.setFontFamilies([family])
                fmt.setFontWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
                fmt.setFontItalic(italic)
                cursor.insertText(text, fmt)
            self.input.setUndoRedoEnabled(True)
            self.input.selectAll()
        self.original_formats = self._formats()
        self.region = index
        self.message("")
        self.input.show()
        for control in self.controls:
            control.show()
        self.set_busy(False)
        self.place_input()
        self.input.setFocus()

    def close_field(self):
        self.region = self.original = None
        self.input.hide()
        for control in self.controls:
            control.hide()

    def _fragments(self, selection=False):
        cursor = self.input.textCursor()
        if selection and not cursor.hasSelection():
            yield "", self.input.currentCharFormat()
            return
        block = self.input.document().begin()
        while block.isValid():
            if block.blockNumber() and not selection:
                yield "\n", block.charFormat()
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                if not selection or (fragment.position() < cursor.selectionEnd()
                                     and fragment.position() + fragment.length() > cursor.selectionStart()):
                    yield fragment.text(), fragment.charFormat()
                it += 1
            block = block.next()

    def _formats(self, selection=False):
        return [(text, fmt.property(_SOURCE_RUN) or 0, (fmt.fontFamilies() or ["Helvetica"])[0],
                 fmt.fontWeight() >= QFont.Weight.Bold, fmt.fontItalic())
                for text, fmt in self._fragments(selection)]

    def _sync_format(self):
        if self.region is None:
            return
        runs = self._formats(selection=True)
        families = {run[2] for run in runs}
        with QSignalBlocker(self.family):
            self.family.setCurrentIndex(self.family.findText(families.pop()) if len(families) == 1 else -1)
        for button, column, label in ((self.bold, 3, tr("F")), (self.italic, 4, tr("K"))):
            values = {run[column] for run in runs}
            button.setChecked(values == {True})
            button.setText(label if len(values) <= 1 else label + "±")

    def _change_family(self, index):
        if index >= 0:
            fmt = QTextCharFormat()
            fmt.setFontFamilies([self.family.itemText(index)])
            self._merge(fmt)

    def _change_style(self, checked):
        fmt = QTextCharFormat()
        if self.sender() is self.bold:
            fmt.setFontWeight(QFont.Weight.Bold if checked else QFont.Weight.Normal)
        else:
            fmt.setFontItalic(checked)
        self._merge(fmt)

    def _merge(self, fmt):
        self.input.mergeCurrentCharFormat(fmt)
        self.input.setFocus()
        self._sync_controls()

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
                (self.input.toPlainText() != self.original or self.size.value() != self.original_size
                 or self._formats() != self.original_formats))

    def _sync_controls(self):
        self._sync_format()
        self.apply.setEnabled(not self.input.isReadOnly() and self.has_draft())

    def set_busy(self, busy):
        self.input.setReadOnly(busy)
        for control in self.controls:
            control.setEnabled(not busy)
        self._sync_controls()

    def _apply(self):
        if self.apply.isEnabled():
            self.applied.emit(self.input.toPlainText(), self.size.value(), self._formats())

    def eventFilter(self, obj, event):
        if obj is self.input and event.type() == QEvent.Type.KeyPress:
            if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
                if event.key() in (Qt.Key.Key_B, Qt.Key.Key_I):
                    button = self.bold if event.key() == Qt.Key.Key_B else self.italic
                    button.click()
                    return True
            if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                self._apply()
                return True
        return super().eventFilter(obj, event)
