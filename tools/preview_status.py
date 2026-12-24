"""The status strip used below document and tool previews."""

import html
import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QWidget, QHBoxLayout, QLabel, QSizePolicy
from tools.app_state import AppState
from tools.theme import _TV, _register_themed


class PreviewStatusBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("previewStatusBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(30)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(12, 0, 12, 0)
        self.row.setSpacing(20)
        self.file_label = QLabel()
        self.file_label.setObjectName("dimLabel")
        # A document name can look like HTML; it must still be shown literally.
        self.file_label.setTextFormat(Qt.TextFormat.PlainText)
        self.file_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # Expanding with an ignored size hint gives the name the remaining
        # middle area without letting a long name widen the whole window.
        self.file_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.file_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.row.addWidget(self.file_label, 1)
        AppState.get().pdf_changed.connect(self._update_file)
        self._update_file(AppState.get().current_pdf)
        _register_themed(self)
        self._apply_theme()

    def _update_file(self, path):
        name = os.path.basename(path) if path else ""
        self.file_label.setText(name)
        # Tooltips also interpret rich text; escape the filename inside an
        # explicit rich-text wrapper so '<' and '&' remain literal.
        self.file_label.setToolTip(f"<qt>{html.escape(name)}</qt>" if name else "")
        self.file_label.setVisible(bool(name))

    def add_label(self, text=""):
        label = QLabel(text)
        label.setObjectName("dimLabel")
        # Existing page details keep their original positions on the left.
        self.row.insertWidget(self.row.indexOf(self.file_label), label)
        return label

    def add_widget(self, widget):
        self.row.insertWidget(self.row.indexOf(self.file_label), widget)

    def _apply_theme(self):
        t = _TV
        self.setStyleSheet(
            f"QWidget#previewStatusBar{{background:{t['panel_bg']};"
            f"border-top:1px solid {t['vdim']};}}"
            f"QLabel{{color:{t['dim']};background:transparent;font-size:11px;}}")
