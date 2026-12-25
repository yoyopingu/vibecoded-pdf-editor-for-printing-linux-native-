"""
Formulare / Reduzieren — fill form fields and flatten them, and the
annotations with them, into the page content.
"""
import os, shutil, gc
from contextlib import closing
from tools.render.document_cache import PDFIUM_LOCK as _pdfium_lock
from PyQt6.QtWidgets import (QVBoxLayout, QPushButton, QLineEdit, QGroupBox,
                             QCheckBox, QComboBox, QScrollArea, QWidget, QFrame)
from tools._base import BasePanel
from tools._base import _model_signature
from tools.app_state import AppState
from tools.i18n import tr
from tools.panels._shared import row
from tools.printing.content import _iter_annots


# ══════════════════════════════════════════════════════════════════════════════
# FORMS
# ══════════════════════════════════════════════════════════════════════════════
def _plain_ink(path):
    """Dark pixels per page when the file is rendered *without* form support —
    i.e. what a printer, a RIP or any non-interactive viewer puts on paper."""
    gc.disable()
    try:
        with _pdfium_lock:
            # The one place that must NOT go through open_document(). This
            # measures the page as something with no form support draws it —
            # a printer, a RIP, a plain viewer — because that is the whole
            # question flattening answers. Opened with a form environment it
            # would report the values pdfium paints from the field, which are
            # exactly the ones flattening exists to replace, and the check
            # would pass on a file where nothing had been baked in at all.
            import pypdfium2 as pdfium
            doc = pdfium.PdfDocument(path)      # no-forms: see above
            try:
                out = []
                for i in range(len(doc)):
                    im = doc[i].render(scale=0.5).to_pil().convert("L")
                    out.append(sum(1 for v in im.get_flattened_data() if v < 128))
                return out
            finally:
                doc.close()
    finally:
        gc.collect(); gc.enable()


def _flatten_form(filled, out, has_values):
    """Bake the filled-in values into the page so they survive printing.

    "Reduzieren (fuer Druck)" used to be `del page["/Annots"]`, which deletes the
    widget annotations — and the widget is *where the value is drawn*. The field
    value stayed in the AcroForm dictionary, so the file still looked filled to
    anything that inspects fields, while the page itself rendered blank. Ticking
    the box that says "for printing" produced an empty form.

    Flattening properly means drawing each widget's appearance stream into the
    page content. pypdf writes a correct appearance when it fills a field, but it
    also sets /NeedAppearances, and qpdf refuses to flatten form fields while
    that flag is set — so it has to be cleared first, which is safe precisely
    because the appearance we are about to bake in is the one pypdf just wrote."""
    import pikepdf
    before = _plain_ink(filled)
    with pikepdf.open(filled) as pdf:
        acro = pdf.Root.get("/AcroForm")
        if acro is not None and "/NeedAppearances" in acro:
            del acro["/NeedAppearances"]
        pdf.flatten_annotations("all")
        # QPDF can leave a widget behind when its appearance is missing or
        # unusable. A global ink increase from another field cannot prove that
        # every field was baked into the page.
        if any(str(annot.get("/Subtype", "")) == "/Widget"
               for page in pdf.pages for annot in _iter_annots(page)):
            raise RuntimeError(tr(
                "Reduzieren hat die ausgefuellten Werte nicht ins Seitenbild "
                "uebernommen — die Datei wurde nicht gespeichert. Bitte ohne "
                "'Reduzieren' erneut speichern."))
        pdf.save(out)
    after = _plain_ink(out)
    # Refuse to hand over a form that lost what was typed into it.
    # A different page count makes the comparison incomplete too; accepting
    # it would silently pass precisely when an entire page was lost.
    if len(after) != len(before) or any(a < b for a, b in zip(after, before)):
        raise RuntimeError(tr(
            "Reduzieren hat Seiteninhalt entfernt — die Datei wurde nicht "
            "gespeichert. Bitte ohne 'Reduzieren' erneut speichern."))
    if has_values and sum(after) <= sum(before):
        raise RuntimeError(tr(
            "Reduzieren hat die ausgefuellten Werte nicht ins Seitenbild "
            "uebernommen — die Datei wurde nicht gespeichert. Bitte ohne "
            "'Reduzieren' erneut speichern."))


class FormsPanel(BasePanel):
    TITLE         = "Formulare / Reduzieren"
    SUBTITLE      = "Formularfelder ausfuellen und einbetten."

    def build_ui(self, layout):
        self._fields = {}
        self._fields_context = None
        lb=QPushButton(tr("  Felder laden")); lb.setObjectName("secondaryBtn")
        lb.clicked.connect(self._load); layout.addWidget(lb)
        grp=QGroupBox(tr("FORMULARFELDER")); grp_vl=QVBoxLayout(grp); grp_vl.setContentsMargins(4,4,4,4)
        self.form_box=QWidget()
        self.form_vbox=QVBoxLayout(self.form_box); self.form_vbox.setContentsMargins(0,0,0,0)
        scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.form_box); scroll.setMinimumHeight(140)
        grp_vl.addWidget(scroll)
        layout.addWidget(grp)
        self.flatten=QCheckBox(tr("Nach dem Speichern reduzieren (fuer Druck)"))
        self.flatten.setChecked(True); layout.addWidget(self.flatten)

    def _load(self):
        # Reading the fields is I/O and pypdf parsing, which used to run right
        # here on the GUI thread — unnoticeable on a small form, a freeze on a
        # heavy one. Only the read goes to the worker: building QCheckBox/
        # QLineEdit widgets from the result has to stay on the GUI thread, so
        # that part happens in _load_done once the read comes back.
        try:
            src = self.require_pdf()
            context = self._current_context()
        except (ValueError, RuntimeError, OSError) as e:
            self.log.log(str(e), error=True); return
        self.log.clear_log()
        try:
            self.run_async(
                lambda report: _read_fields(src, report),
                on_done=lambda fields: self._load_done(fields, context),
                busy_label="Felder werden geladen …",
                source_paths=(src,),
            )
        except (ValueError, RuntimeError, OSError) as exc:
            self.log.log(str(exc), error=True)

    def _current_context(self):
        """The visible document and revisions the loaded field values belong to."""
        state = AppState.get()
        path, model = state.current_pdf, state.page_model
        if model is not None:
            return (model, _model_signature(model, path))
        stat = os.stat(path)
        return (None, path, stat.st_dev, stat.st_ino, stat.st_size,
                stat.st_mtime_ns, stat.st_ctime_ns)

    def _context_matches(self, context):
        try:
            return context is not None and context == self._current_context()
        except (OSError, ValueError):
            return False

    def _load_done(self, fields, context):
        # A tab switch or page edit while the worker was reading must not put
        # the previous document's fields into the currently displayed form.
        if not self._context_matches(context):
            self.log.log(tr("Das Dokument wurde geändert. Bitte Formularfelder erneut laden."),
                         error=True)
            return
        self._fields_context = context
        self._fields.clear()
        while self.form_vbox.count():
            item = self.form_vbox.takeAt(0)
            if item.layout():
                while item.layout().count():
                    child = item.layout().takeAt(0)
                    if child.widget(): child.widget().deleteLater()
                item.layout().deleteLater()
            elif item.widget():
                item.widget().deleteLater()
        if not fields:
            self.log.log(tr("Keine Formularfelder gefunden.")); return
        for name, ft, val, states, flags in fields:
            if flags & 1 or ft == "/Sig":
                continue  # read-only fields and signatures are not editable
            if ft == "/Btn":
                # Push buttons are actions, not editable values. Treat radio
                # groups as choices and preserve the checkbox's export name.
                if flags & (1 << 16):
                    continue
                on_states = [state for state in states if state != "/Off"]
                if flags & (1 << 15) or len(on_states) > 1:
                    w = QComboBox()
                    choices = list(states)
                    if val in ("", "/Off") and "/Off" not in choices:
                        choices.insert(0, "/Off")
                    for state in choices:
                        w.addItem(tr("Keine Auswahl") if state == "/Off"
                                  else state.lstrip("/"), state)
                    selected = w.findData(val or "/Off")
                    if selected < 0:
                        w.addItem(val.lstrip("/"), val)
                        selected = w.count() - 1
                    w.setCurrentIndex(selected)
                else:
                    w = QCheckBox()
                    w.setProperty("form_on_value", on_states[0])
                    w.setChecked(val == on_states[0])
            elif ft == "/Ch":
                w = QComboBox()
                w.setEditable(bool(flags & (1 << 18)))
                for export_value, label in states:
                    w.addItem(label, export_value)
                selected = w.findData(val)
                if selected < 0 and not val:
                    w.insertItem(0, tr("Keine Auswahl"), "")
                    selected = 0
                elif selected < 0 and w.isEditable():
                    w.setCurrentIndex(-1)
                    w.setEditText(val)
                elif selected < 0:
                    w.addItem(val, val)
                    selected = w.count() - 1
                if selected >= 0:
                    w.setCurrentIndex(selected)
            else:
                w = QLineEdit(); w.setText(str(val) if val else "")
            self._fields[name] = w
            self.form_vbox.addLayout(row(name, w))
        if self._fields:
            self.log.log(tr('{p0} Feld(er) geladen.').format(p0=len(self._fields)))
        else:
            self.log.log(tr("Keine Formularfelder gefunden."))

    def _run_action(self):
        # Read widget values here; writing and optional flattening go to a worker.
        src = self.require_pdf()
        if self._fields_context is None:
            raise ValueError(tr("Bitte zuerst Formularfelder laden."))
        if not self._context_matches(self._fields_context):
            raise ValueError(tr("Das Dokument wurde geändert. Bitte Formularfelder erneut laden."))
        out = self.save_pdf("Ausgefuelltes Formular speichern als")
        if not out: raise ValueError(tr("Kein Ausgabepfad."))
        # A native file dialog processes events; the active document may have
        # changed while the operator chose the destination.
        if not self._context_matches(self._fields_context):
            raise ValueError(tr("Das Dokument wurde geändert. Bitte Formularfelder erneut laden."))
        data = {name: _field_value(widget) for name, widget in self._fields.items()}
        flatten = self.flatten.isChecked()

        self.run_async(
            lambda report: _fill_form(src, out, data, flatten, report),
            on_done=self._form_done,
            busy_label="Formular wird ausgefüllt …",
            source_paths=(src,),
        )
        return None

    def _form_done(self, result):
        out, n_fields = result
        self.log.log(tr('Formular ausgefuellt ({p0} Felder)').format(p0=n_fields))
        self.open_result(out, tr("Formular ausgefuellt"))


def _field_value(widget):
    if isinstance(widget, QCheckBox):
        return widget.property("form_on_value") if widget.isChecked() else "/Off"
    if isinstance(widget, QComboBox):
        index = widget.currentIndex()
        if (index < 0 or (widget.isEditable()
                          and widget.currentText() != widget.itemText(index))):
            return widget.currentText()
        return widget.currentData()
    return widget.text()


def _read_fields(src, report):
    """The form field names, types and current values in `src`, on a worker
    thread. Plain data only — the panel builds widgets from it on the GUI
    thread, in _load_done."""
    from pypdf import PdfReader
    report(tr("Lese Formularfelder …"))
    with PdfReader(src, strict=False) as reader:
        return _form_field_data(reader.get_fields())


def _form_field_data(fields):
    """Convert reader-owned field objects into plain data while it is open."""
    if not fields:
        return []
    result = []
    for name, field in fields.items():
        ft = str(field.get("/FT", ""))
        value = str(field.get("/V", ""))
        flags = int(field.get("/Ff", 0))
        raw_states = field.get("/_States_", [])
        states = [str(state) for state in raw_states]
        if ft == "/Ch":
            if flags & (1 << 21) and not flags & 1:
                raise ValueError(tr("Mehrfachauswahl im Formularfeld „{p0}“ wird nicht unterstützt.").format(p0=name))
            states = [(str(option[0]), str(option[1]))
                      if isinstance(option, (list, tuple)) and len(option) == 2
                      else (str(option), str(option)) for option in raw_states]
            if not flags & ((1 << 17) | 1) and any(a != b for a, b in states):
                raise ValueError(tr("Die Auswahlliste „{p0}“ wird nicht unterstützt.").format(p0=name))
        if ft == "/Btn" and not flags & ((1 << 16) | 1):
            if not any(state != "/Off" for state in states):
                raise ValueError(tr("Die Auswahlwerte des Formularfelds „{p0}“ konnten nicht gelesen werden.").format(p0=name))
            if value not in ("", "/Off") and value not in states:
                raise ValueError(tr("Der Wert des Formularfelds „{p0}“ ist ungültig.").format(p0=name))
        result.append((name, ft, value, states, flags))
    return result


def _fill_form(src, out, data, flatten, report):
    """Write `src` with `data` filled in, optionally flattened. Plain data only."""
    from pypdf import PdfReader, PdfWriter
    report(tr("Schreibe Datei …"))
    if not data:
        # No fields were loaded, so there is nothing to fill in. pypdf answers
        # this with "No /AcroForm dictionary in PDF of PdfWriter Object", which
        # arrived as an unexpected exception and printed a traceback at someone
        # who simply picked a PDF that is not a form.
        raise ValueError(tr(
            "Diese PDF enthält keine Formularfelder.\n"
            "\"Felder laden\" zeigt, was ausfüllbar ist."))
    with PdfReader(src, strict=False) as reader, closing(PdfWriter()) as writer:
        writer.append(reader)
        return _fill_open_form(reader, writer, out, data, flatten, report)


def _fill_open_form(reader, writer, out, data, flatten, report):
    """Fill and publish while the source and destination objects are owned."""
    import tempfile
    from pypdf.generic import NameObject, TextStringObject
    # pypdf paints a combo's /V literally, but /Opt can give that export
    # value a different display label. Paint the label, then restore /V so
    # both the printed appearance and the machine-readable value are right.
    appearance_data = dict(data)
    fields = reader.get_fields() or {}
    for name, value in data.items():
        field = fields.get(name)
        if field and field.get("/FT") == "/Ch" and int(field.get("/Ff", 0)) & (1 << 17):
            for option in field.get("/_States_", []):
                if isinstance(option, (list, tuple)) and len(option) == 2 and str(option[0]) == value:
                    appearance_data[name] = str(option[1])
                    break
    for page in writer.pages:
        writer.update_page_form_field_values(page, appearance_data)
    for name, field in (writer.get_fields() or {}).items():
        if name in data and appearance_data[name] != data[name]:
            field.indirect_reference.get_object()[NameObject("/V")] = TextStringObject(data[name])
    # Verify a staged result before replacing the destination. Flattening
    # can fail after writing its PDF, and must not destroy an existing file.
    with tempfile.TemporaryDirectory(prefix=".folio-form-",
                                     dir=os.path.dirname(os.path.abspath(out))) as stage:
        filled = os.path.join(stage, "filled.pdf")
        candidate = os.path.join(stage, "result.pdf")
        with open(filled, "wb") as f: writer.write(f)
        if flatten:
            report(tr("Formular wird reduziert …"))
            _flatten_form(filled, candidate,
                          has_values=any(str(v).strip() not in ("", "/Off")
                                         for v in data.values()))
        else:
            shutil.copyfile(filled, candidate)
        report.check()
        os.replace(candidate, out)
    return out, len(data)
