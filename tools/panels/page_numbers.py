"""
Seitenzahlen — stamp page numbers onto the pages.
"""
import io
import os
import tempfile
from contextlib import closing
from PyQt6.QtWidgets import QVBoxLayout, QLineEdit, QSpinBox, QComboBox, QGroupBox
from tools.app_state import AppState
from tools._base import BasePanel
from tools.i18n import tr
from tools.page_numbering import number_label, number_position
from tools.pagebox import (_display_matrix, _mat_inv, _visible_box,
                           _visible_size, _inherited_rotate, write_view_pages)
from tools.panels._shared import row


# ══════════════════════════════════════════════════════════════════════════════
# PAGE NUMBERS
# ══════════════════════════════════════════════════════════════════════════════
class PageNumbersPanel(BasePanel):
    TITLE         = "Seitenzahlen"
    SUBTITLE      = "Seitenzahlen auf jede Seite stempeln."

    def __init__(self, parent=None):
        self._overlay_token = object()
        self._result_path = None
        super().__init__(parent)
        AppState.get().pdf_changed.connect(self._document_changed)
        token = self._overlay_token
        self.destroyed.connect(
            lambda *_: AppState.get().clear_preview_overlay(token))

    def _preview_settings(self):
        return {
            "kind": "page_numbers",
            "path": AppState.get().current_pdf,
            "position": self.pos.currentIndex(),
            "prefix": self.prefix.text(),
            "suffix": self.suffix.text(),
            "start": self.start_spin.value(),
            "skip": self.skip_spin.value(),
            "font_size": self.font_spin.value(),
            "margin": self.margin_spin.value(),
        }

    def _publish_preview(self):
        state = AppState.get()
        if (self.isVisible() and state.current_pdf
                and state.current_pdf != self._result_path):
            state.set_preview_overlay(self._overlay_token,
                                      self._preview_settings())
        else:
            state.clear_preview_overlay(self._overlay_token)

    def _settings_changed(self, *_):
        self._result_path = None
        self._publish_preview()

    def _document_changed(self, *_):
        self._publish_preview()

    def showEvent(self, event):
        super().showEvent(event)
        self._publish_preview()

    def hideEvent(self, event):
        AppState.get().clear_preview_overlay(self._overlay_token)
        super().hideEvent(event)

    def build_ui(self, layout):
        ob = QGroupBox(tr("EINSTELLUNGEN")); ol = QVBoxLayout(ob)

        self.pos = QComboBox()
        self.pos.addItems([tr("Unten Mitte"), tr("Unten Links"), tr("Unten Rechts"),
                           tr("Oben Mitte"),  tr("Oben Links"),  tr("Oben Rechts")])
        ol.addLayout(row(tr("Position:"), self.pos))

        self.prefix = QLineEdit(); self.prefix.setPlaceholderText(tr("z.B. Seite "))
        ol.addLayout(row(tr("Praefix:"), self.prefix))

        self.suffix = QLineEdit(); self.suffix.setPlaceholderText(tr("z.B.  / {gesamt}"))
        ol.addLayout(row(tr("Suffix:"), self.suffix))

        self.start_spin = QSpinBox(); self.start_spin.setRange(0,9999); self.start_spin.setValue(1)
        ol.addLayout(row(tr("Startnummer:"), self.start_spin))

        self.skip_spin = QSpinBox(); self.skip_spin.setRange(0,999); self.skip_spin.setValue(0)
        ol.addLayout(row(tr("Erste N Seiten ueberspringen:"), self.skip_spin))

        self.font_spin = QSpinBox(); self.font_spin.setRange(5,48); self.font_spin.setValue(10)
        ol.addLayout(row(tr("Schriftgroesse (pt):"), self.font_spin))

        self.margin_spin = QSpinBox(); self.margin_spin.setRange(5,100); self.margin_spin.setValue(20)
        ol.addLayout(row(tr("Abstand vom Rand (pt):"), self.margin_spin))

        layout.addWidget(ob)
        self.pos.currentIndexChanged.connect(self._settings_changed)
        for field in (self.prefix, self.suffix):
            field.textChanged.connect(self._settings_changed)
        for field in (self.start_spin, self.skip_spin,
                      self.font_spin, self.margin_spin):
            field.valueChanged.connect(self._settings_changed)

    def _run_action(self):
        src = self.require_pdf()
        out = self.save_pdf("PDF mit Seitenzahlen speichern als")
        if not out:
            raise ValueError(tr("Kein Ausgabepfad."))
        settings = (self.skip_spin.value(), self.start_spin.value(),
                    self.font_spin.value(), self.margin_spin.value(),
                    self.pos.currentIndex(), self.prefix.text(), self.suffix.text())

        def done(count):
            self._result_path = out
            self.open_result(out, tr("Mit Seitenzahlen"))
            self.log.log(tr('Seitenzahlen auf {p0} Seiten hinzugefuegt').format(p0=count))

        self.run_async(lambda report: _number_pages(src, out, settings, report),
                       on_done=done, source_paths=(src,))


def _number_pages(src, out, settings, report):
    """Stamp the captured view in a worker and publish only a complete file."""
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas as rl_canvas

    skip, start, fs, margin, pos_idx, prefix, suffix = settings
    report.check()
    with PdfReader(src, strict=False) as reader:
        n = len(reader.pages)
    # PdfWriter's context manager writes its configured file but does not
    # close the writer; closing() also releases it on cancellation or failure.
    with closing(PdfWriter()) as writer:
        # Append preserves the document's form and stamps only the writer's copy.
        pages = write_view_pages(writer, [(src, i) for i in range(n)], check=report.check)
        for i, page in enumerate(pages):
            report.check()
            label = number_label(i, n, skip, start, prefix, suffix)
            if label is None:
                continue
            # Place the number in displayed CropBox coordinates, then map it
            # back: a MediaBox or unrotated coordinate puts it outside the view.
            box = _visible_box(page)
            pw, ph = _visible_size(page)
            with io.BytesIO() as packet:
                c = rl_canvas.Canvas(packet, pagesize=(pw, ph))
                c.setFont("Helvetica", fs)
                x, y, alignment = number_position(pw, ph, fs, margin, pos_idx)
                if alignment == "center":
                    c.drawCentredString(x, y, label)
                elif alignment == "left":
                    c.drawString(x, y, label)
                else:
                    c.drawRightString(x, y, label)
                c.save()
                packet.seek(0)
                placed = _mat_inv(_display_matrix(box, _inherited_rotate(page)))
                with PdfReader(packet) as stamp:
                    page.merge_transformed_page(stamp.pages[0], placed, expand=False)
            report(tr("Seite {p0} / {p1}").format(p0=i + 1, p1=n))

        report.check()
        # A failed or cancelled write must not truncate an existing destination.
        with tempfile.TemporaryDirectory(prefix=".folio-numbers-",
                                         dir=os.path.dirname(os.path.abspath(out))) as stage:
            candidate = os.path.join(stage, "result.pdf")
            with open(candidate, "wb") as f:
                writer.write(f)
            report.check()
            os.replace(candidate, out)
    return max(0, n - skip)
