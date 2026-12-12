"""Export the open document with the same converters as Save As."""

from PyQt6.QtWidgets import QComboBox, QGroupBox, QSpinBox, QVBoxLayout, QWidget

from tools._base import BasePanel, make_label
from tools.export import export_formats
from tools.i18n import tr
from tools.panels._shared import row


class ExportFilePanel(BasePanel):
    TITLE = "Datei exportieren"
    RUN_LABEL = "Exportieren…"

    def __init__(self, export_copy=None):
        self._export_copy = export_copy
        super().__init__()

    def build_ui(self, layout):
        group = QGroupBox(tr("Ausgabeformat"))
        fields = QVBoxLayout(group)
        self.format = QComboBox()
        self.format.setAccessibleName(tr("Ausgabeformat"))
        for fmt in export_formats():
            self.format.addItem(fmt.dialog_filter().replace("*.", "."), fmt)
        fields.addWidget(self.format)
        self.output_note = make_label("", dim=True)
        fields.addWidget(self.output_note)

        self.dpi = QSpinBox()
        self.dpi.setRange(72, 600)
        self.dpi.setValue(300)
        self.dpi.setSuffix(" dpi")
        self.dpi_controls = self._field(fields, tr("Auflösung (DPI):"), self.dpi)

        self.quality = QSpinBox()
        self.quality.setRange(1, 100)
        self.quality.setValue(95)
        self.quality.setSuffix(" %")
        self.quality_controls = self._field(fields, tr("Bildqualität"), self.quality)

        self.png_level = QSpinBox()
        self.png_level.setRange(0, 9)
        self.png_level.setValue(6)
        self.png_controls = self._field(fields, tr("PNG-Komprimierung"), self.png_level)

        self.tiff_compression = QComboBox()
        self.tiff_compression.addItem(tr("Deflate (verlustfrei)"), "tiff_deflate")
        self.tiff_compression.addItem(tr("LZW (verlustfrei)"), "tiff_lzw")
        self.tiff_compression.addItem(tr("Unkomprimiert"), "raw")
        self.tiff_controls = self._field(fields, tr("TIFF-Komprimierung"), self.tiff_compression)

        layout.addWidget(group)
        self.format.currentIndexChanged.connect(self._format_changed)
        self._format_changed()

    @staticmethod
    def _field(layout, label, widget):
        container = QWidget()
        container.setObjectName("exportField")
        container.setStyleSheet("QWidget#exportField{background:transparent;}")
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        widget.setAccessibleName(label)
        box.addLayout(row(label, widget))
        layout.addWidget(container)
        return container

    def _format_changed(self):
        fmt = self.format.currentData()
        self.dpi_controls.setVisible(fmt.backend == "image")
        self.quality_controls.setVisible(fmt.has_quality)
        self.png_controls.setVisible(fmt.key == "png")
        self.tiff_controls.setVisible(fmt.key == "tiff")
        note = ""
        if fmt.per_page:
            note = tr("Eine Datei pro Seite.")
        elif fmt.key == "tiff":
            note = tr("Alle Seiten in einer TIFF-Datei.")
        self.output_note.setText(note)
        self.output_note.setVisible(bool(note))

    def _run_action(self):
        if self._export_copy is None:
            raise ValueError(tr("Keine PDF geladen."))
        fmt = self.format.currentData()
        compression = {"png": self.png_level.value(),
                       "tiff": self.tiff_compression.currentData()}.get(fmt.key)
        self._export_copy(fmt, dpi=self.dpi.value(), quality=self.quality.value(),
                          compression=compression)
