"""Format a selection on the canvas and review the staged PDF before applying."""
from PyQt6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QTextCharFormat, QTextFormat
from PyQt6.QtWidgets import (
    QColorDialog, QComboBox, QDoubleSpinBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from tools.app_state import AppState
from tools.i18n import tr
from tools.theme import _TV, _register_themed


_SOURCE_RUN = QTextFormat.Property.UserProperty.value
_POINT_SIZE = _SOURCE_RUN + 1
_INK = _SOURCE_RUN + 2


class _FontPicker(QComboBox):
    def __init__(self):
        super().__init__()
        self.setPlaceholderText(tr("Gemischt"))
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(6)
        self.popup = QWidget(self, Qt.WindowType.Popup)
        self.popup.setObjectName("textFontPopup")
        self.popup.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(self.popup)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Schriftart suchen"))
        self.search.setAccessibleName(tr("Schriftart suchen"))
        self.search.setClearButtonEnabled(True)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)
        self.results = QListWidget()
        self.results.setAccessibleName(tr("Schriftart"))
        self.results.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.results.itemClicked.connect(lambda item: self._choose(item.text()))
        layout.addWidget(self.results, 1)
        self.empty = QLabel(tr("Keine passende Schriftart."))
        layout.addWidget(self.empty)
        self.search.textChanged.connect(self._filter)

    def showPopup(self):
        self.search.clear()
        self._filter("")
        area = self.screen().availableGeometry()
        below = self.mapToGlobal(QPoint(0, self.height()))
        above = self.mapToGlobal(QPoint(0, 0))
        below_space = area.bottom() - below.y()
        above_space = above.y() - area.top()
        opens_up = below_space < min(360, above_space)
        height = min(360, above_space if opens_up else below_space)
        width = min(area.width(), max(250, self.width()))
        x = max(area.left(), min(below.x(), area.right() - width + 1))
        self.popup.setGeometry(x, above.y() - height if opens_up else below.y(), width, height)
        self.popup.show()
        self.search.setFocus()

    def hidePopup(self):
        self.popup.hide()
        super().hidePopup()

    def _filter(self, query):
        match = query.strip().casefold()
        names = [self.itemText(i) for i in range(self.count())]
        names = [name for name in names if match in name.casefold()]
        self.results.clear()
        self.results.addItems(names)
        for row, name in enumerate(names):
            self.results.item(row).setToolTip(name)
        self.results.setVisible(bool(names))
        self.empty.setVisible(not names)
        if names:
            current = self.currentText()
            self.results.setCurrentRow(names.index(current) if not match and current in names else 0)

    def _choose(self, name):
        self.hidePopup()
        self.setCurrentText(name)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Escape:
                self.hidePopup()
                self.setFocus()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                item = self.results.currentItem()
                if item is not None:
                    self._choose(item.text())
                return True
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self.results.count():
                step = 1 if key == Qt.Key.Key_Down else -1
                row = self.results.currentRow() + step
                self.results.setCurrentRow(max(0, min(self.results.count() - 1, row)))
                return True
        return super().eventFilter(obj, event)


class PageTextEditor(QWidget):
    applied = pyqtSignal(str, list, bool)
    resume = pyqtSignal()
    cancelled = pyqtSignal()

    def __init__(self, canvas, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self.original = self.region = None
        self.previewing = False
        self.setObjectName("pageTextEditor")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(self)
        self.setFixedWidth(208)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        title = QLabel(tr("Text bearbeiten"))
        title.setObjectName("textEditorTitle")
        layout.addWidget(title)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.preview_label = QLabel(tr("Vorschau der Textänderung"))
        self.preview_label.setWordWrap(True)
        layout.addWidget(self.preview_label)
        self.tools = QWidget()
        self.tools.setObjectName("textTools")
        tools = QVBoxLayout(self.tools)
        tools.setContentsMargins(0, 0, 0, 0)
        tools.setSpacing(6)
        layout.addWidget(self.tools)
        self.family = _FontPicker()
        self.family.setAccessibleName(tr("Schriftart"))
        self.family.currentIndexChanged.connect(self._change_family)
        font_label = QLabel(tr("Schriftart"))
        font_label.setBuddy(self.family)
        tools.addWidget(font_label)
        tools.addWidget(self.family)
        bar = QHBoxLayout()
        bar.setSpacing(5)
        self.size = QDoubleSpinBox()
        self.size.setAccessibleName(tr("Schriftgröße"))
        self.size.setToolTip(tr("Schriftgröße"))
        self.size.setSuffix(" pt")
        self.size.setRange(0, 2000)
        self.size.setSpecialValueText("—")
        self.size.setSingleStep(.5)
        self.size.setMaximumWidth(122)
        self.size.setKeyboardTracking(False)
        self.size.valueChanged.connect(self._change_size)
        size_label = QLabel(tr("Schriftgröße"))
        size_label.setBuddy(self.size)
        tools.addWidget(size_label)
        tools.addWidget(self.size)
        tools.addLayout(bar)
        bar.addStretch()
        self.bold = QPushButton(tr("F"))
        self.italic = QPushButton(tr("K"))
        self.color = QPushButton()
        for button, label in ((self.bold, tr("Fett")), (self.italic, tr("Kursiv")),
                              (self.color, tr("Textfarbe"))):
            button.setObjectName("textStyle")
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.setFixedWidth(36)
            bar.insertWidget(bar.count() - 1, button)
        for button in (self.bold, self.italic):
            button.setCheckable(True)
            button.clicked.connect(self._change_style)
        self.bold.setStyleSheet("font-weight:bold;")
        self.italic.setStyleSheet("font-style:italic;")
        self.color.clicked.connect(self._choose_color)
        self.actions = QWidget()
        self.actions.setObjectName("textActions")
        actions = QVBoxLayout(self.actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        layout.addWidget(self.actions)
        layout.addStretch()
        self.preview = QPushButton(tr("Vorschau"))
        self.apply = QPushButton(tr("Übernehmen"))
        self.apply.setToolTip(tr("Übernehmen (Strg+Eingabe)"))
        self.cancel = QPushButton(tr("Abbrechen"))
        self.cancel.setToolTip(tr("Abbrechen (Esc)"))
        for button in (self.apply, self.preview, self.cancel):
            button.setObjectName("actionBtn" if button is self.apply else "secondaryBtn")
            actions.addWidget(button)
        self.preview.clicked.connect(self._preview)
        self.apply.clicked.connect(self._apply)
        self.cancel.clicked.connect(self.cancelled.emit)
        self.input = QPlainTextEdit(canvas)
        self.input.setObjectName("pageTextInput")
        self.input.setAccessibleName(tr("Text im ausgewählten Bereich"))
        self.input.installEventFilter(self)
        self.input.textChanged.connect(self._draft_changed)
        for signal in (self.input.undoAvailable, self.input.redoAvailable):
            signal.connect(AppState.get().history_changed)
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
            f"border-right:1px solid {palette['border']};}}"
            "QLabel#textEditorTitle{font-weight:600;}"
            "QWidget#textTools,QWidget#textActions,QWidget#pageTextEditor QLabel{background:transparent;}"
            "QWidget#pageTextEditor QPushButton#actionBtn,"
            "QWidget#pageTextEditor QPushButton#secondaryBtn{min-height:32px;padding:0 10px;}"
            "QWidget#pageTextEditor QComboBox{min-height:32px;}"
            "QWidget#pageTextEditor QDoubleSpinBox{min-height:32px;max-height:32px;}"
            "QPushButton#textStyle{padding:0;min-height:32px;border-radius:5px;"
            f"background:{palette['btn_bg']};color:{palette['text']};border:1px solid {palette['border']};}}"
            f"QPushButton#textStyle:hover{{border-color:{palette['acc']};}}"
            f"QPushButton#textStyle:checked{{background:{palette['sel_bg']};"
            f"border-color:{palette['acc']};}}")
        self.family.popup.setStyleSheet(
            f"QWidget#textFontPopup{{background:{palette['panel_bg']};"
            f"border:1px solid {palette['input_brd']};}}"
            f"QListWidget{{background:{palette['input_bg']};color:{palette['text']};border:0;"
            f"selection-background-color:{palette['sel_bg']};selection-color:{palette['text']};}}"
            "QListWidget::item{padding:5px 8px;}"
            "QWidget#textFontPopup QLabel{background:transparent;}")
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
        self.details = info["details"]
        with QSignalBlocker(self.family):
            self.family.clear()
            self.family.addItems(families)
        with QSignalBlocker(self.input):
            self.input.setUndoRedoEnabled(False)
            self.input.clear()
            cursor = self.input.textCursor()
            for source, (text, family, bold, italic) in enumerate(info["runs"]):
                fmt = QTextCharFormat()
                fmt.setProperty(_SOURCE_RUN, source)
                fmt.setFontFamilies([family])
                fmt.setFontWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
                fmt.setFontItalic(italic)
                size, ink = self.details[source]
                self._set_size(fmt, size)
                fmt.setProperty(_INK, ink)
                cursor.insertText(text, fmt)
            self.input.setUndoRedoEnabled(True)
            self.input.selectAll()
        self.original_formats = self._formats()
        self.region = index
        self.actions.show()
        self.show_preview(False)
        AppState.get().history_changed.emit()

    def close_field(self):
        self.region = self.original = None
        self.input.hide()
        self.preview_label.hide()
        self.tools.hide()
        self.actions.hide()
        self.previewing = False
        AppState.get().history_changed.emit()

    def show_preview(self, enabled):
        self.previewing = enabled
        self.input.setVisible(not enabled)
        self.tools.setVisible(not enabled)
        self.preview.setText(tr("Weiter bearbeiten") if enabled else tr("Vorschau"))
        self.preview_label.setVisible(enabled)
        self.message("")
        self.set_busy(False)
        if enabled:
            self.canvas.setFocus()
        else:
            self.place_input()
            self.input.setFocus()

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
        runs = []
        for text, fmt in self._fragments(selection):
            index = fmt.property(_SOURCE_RUN) or 0
            size, ink = self.details[index]
            runs.append((text, index, (fmt.fontFamilies() or ["Helvetica"])[0],
                         fmt.fontWeight() >= QFont.Weight.Bold, fmt.fontItalic(),
                         fmt.property(_POINT_SIZE) or size,
                         fmt.property(_INK) if fmt.hasProperty(_INK) else ink))
        return runs

    @staticmethod
    def _set_size(fmt, size):
        # Keep the draft readable on posters and tiny labels. Preview renders
        # the exact PDF size, independent of the screen's font resolution.
        fmt.setProperty(_POINT_SIZE, size)
        fmt.setFontPointSize(max(10., min(32., size)))

    def _change_size(self, size):
        if size > 0:
            fmt = QTextCharFormat()
            self._set_size(fmt, size)
            self._merge(fmt, focus=False)
        else:
            self._sync_format()

    def _choose_color(self):
        color = QColorDialog.getColor(QColor.fromRgb(self.ink or 0), self, tr("Textfarbe"))
        if color.isValid():
            self._change_color(color.rgb() & 0xffffff)

    def _change_color(self, ink):
        fmt = QTextCharFormat()
        fmt.setProperty(_INK, ink)
        self._merge(fmt)

    def _show_ink(self, ink):
        if hasattr(self, "ink") and self.ink == ink:
            return
        self.ink = ink
        value = tr("Gemischt") if ink is None else f"#{ink:06X}"
        self.color.setToolTip(tr("Textfarbe") + "  " + value)
        self.color.setText("±" if ink is None else "")
        self.color.setStyleSheet("" if ink is None else
                                 f"QPushButton#textStyle{{background:{value};margin:5px;"
                                 "min-height:20px;border-radius:4px;}")

    def _sync_format(self):
        if self.region is None:
            return
        runs = self._formats(selection=True)
        families = {run[2] for run in runs}
        with QSignalBlocker(self.family):
            self.family.setCurrentIndex(self.family.findText(families.pop()) if len(families) == 1 else -1)
        sizes = {round(run[5], 2) for run in runs}
        with QSignalBlocker(self.size):
            self.size.setValue(sizes.pop() if len(sizes) == 1 else 0)
        inks = {run[6] for run in runs}
        self._show_ink(inks.pop() if len(inks) == 1 else None)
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

    def _merge(self, fmt, focus=True):
        self.input.mergeCurrentCharFormat(fmt)
        if focus:
            self.input.setFocus()
        self._sync_controls()

    def place_input(self):
        if self.region is None or self.previewing:
            return
        box = self.canvas.text_region_rect(self.region)
        if box is None:
            return
        # The field remains upright on a rotated page and has enough room
        # for the caret and scrolling even when the box itself is tiny.
        visible = self.canvas.rect().adjusted(6, 6, -6, -6)
        width = min(visible.width(), max(280, round(box.width()) + 22))
        rows = max(1, self.input.document().lineCount())
        content_height = self.input.fontMetrics().height() * rows + 32
        height = min(visible.height(), max(64, min(250, max(content_height, round(box.height()) + 52))))
        if min(width, height) <= 0:
            return
        x = max(visible.left(), min(round(box.left()), visible.right() - width + 1))
        y = max(visible.top(), min(round(box.top()), visible.bottom() - height + 1))
        self.input.setGeometry(x, y, width, height)
        self.input.raise_()

    def has_draft(self):
        return self.region is not None and self._formats() != self.original_formats

    def _draft_changed(self):
        self.message("")
        self._sync_controls()
        self.place_input()

    def _sync_controls(self):
        self._sync_format()
        enabled = not self.input.isReadOnly() and self.has_draft()
        self.apply.setEnabled(enabled)
        self.preview.setEnabled(enabled)

    def set_busy(self, busy):
        self.input.setReadOnly(busy)
        self.tools.setEnabled(not busy)
        self.cancel.setEnabled(not busy)
        self._sync_controls()
        AppState.get().history_changed.emit()

    def _preview(self):
        if self.previewing:
            self.resume.emit()
        else:
            self._apply(preview=True)

    def _apply(self, checked=False, *, preview=False):
        if self.apply.isEnabled():
            formats = self._formats()
            self.applied.emit("".join(run[0] for run in formats), formats, preview)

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
