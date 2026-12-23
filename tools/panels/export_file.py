"""Export the open document with the same converters as Save As."""

from PyQt6.QtWidgets import QComboBox, QGroupBox, QSpinBox, QVBoxLayout, QWidget

from tools._base import BasePanel, make_label
from tools.export import export_formats
from tools.i18n import tr
from tools.panels._shared import row
from tools.panels.pdfx import PdfxOptions

PDFX = "pdfx"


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
        # Not in the Save As catalog: it is a conversion for the press, whose
        # result opens as a new tab to be looked at before it leaves the shop.
        self.format.insertItem(1, tr("PDF/X (druckfertig, CMYK)"), PDFX)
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

        self.pdfx = PdfxOptions(self)
        fields.addWidget(self.pdfx)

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
        pdfx = fmt == PDFX
        self.pdfx.setVisible(pdfx)
        if pdfx:
            self.pdfx.refresh_condition()
        # Built before the action row on the first call, when the default stands.
        if hasattr(self, "run_btn"):
            self.run_btn.setText(tr("PDF/X exportieren" if pdfx else self.RUN_LABEL))
        if pdfx:
            for widget in (self.dpi_controls, self.quality_controls, self.png_controls,
                           self.tiff_controls, self.output_note):
                widget.hide()
            return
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

    def _busy_changed(self, busy):
        self.format.setEnabled(not busy)

    def showEvent(self, event):
        super().showEvent(event)
        # The press settings can be changed from the menu in the meantime.
        if self.format.currentData() == PDFX:
            self.pdfx.refresh_condition()

    def _run_action(self):
        fmt = self.format.currentData()
        if fmt == PDFX:
            return self.pdfx.export()
        if self._export_copy is None:
            raise ValueError(tr("Keine PDF geladen."))
        compression = {"png": self.png_level.value(),
                       "tiff": self.tiff_compression.currentData()}.get(fmt.key)
        self._export_copy(fmt, dpi=self.dpi.value(), quality=self.quality.value(),
                          compression=compression)
