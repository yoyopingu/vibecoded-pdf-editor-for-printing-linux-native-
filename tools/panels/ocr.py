"""
OCR — make a scanned PDF searchable: ocrmypdf where it is installed, and
tesseract's own PDF renderer where it is not.
"""
import os, subprocess, shutil
from contextlib import closing
from tools.render.document_cache import PDFIUM_LOCK as _pdfium_lock
from PyQt6.QtWidgets import QVBoxLayout, QComboBox, QGroupBox, QCheckBox
from tools._base import BasePanel, make_label
from tools.i18n import get_language, tr
from tools.panels._shared import row
from tools.render.document_cache import open_document as _open_pdf


# ══════════════════════════════════════════════════════════════════════════════
# OCR
# ══════════════════════════════════════════════════════════════════════════════
def _run_ocr(src, out, lang, deskew, skip, report):
    """Run OCR on a worker thread (via BasePanel.run_async). Returns
    (out_path, summary); raises on failure."""
    import tempfile
    from pypdf import PdfReader
    from tools.pagebox import materialize_visible
    # ocrmypdf renders through Ghostscript, which sizes the page from the
    # MediaBox. A cropped file would be read as the hidden original. Bake
    # the visible page first; a file that hides nothing is left untouched.
    fd, baked_path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    try:
        report.check()
        if materialize_visible(src, baked_path):
            src = baked_path
        else:
            os.remove(baked_path)
            baked_path = None
        report.check()
        # Both backends write to a fresh file on the destination filesystem.
        # A failed or cancelled OCR must not destroy an existing output.
        with tempfile.TemporaryDirectory(prefix='.folio-ocr-',
                                         dir=os.path.dirname(os.path.abspath(out))) as stage:
            candidate = os.path.join(stage, 'result.pdf')
            _, summary = _run_ocr_on(src, candidate, lang, deskew, skip, report)
            report.check()
            with open(src, 'rb') as original, open(candidate, 'rb') as result:
                before = len(PdfReader(original, strict=False).pages)
                after = len(PdfReader(result, strict=False).pages)
            if not before or before != after:
                raise RuntimeError(tr('OCR-Ausgabe hat eine unerwartete Seitenzahl.'))
            report.check()
            os.replace(candidate, out)
        return out, summary
    finally:
        if baked_path:
            try:
                os.remove(baked_path)
            except OSError:
                pass


def _run_ocr_on(src, out, lang, deskew, skip, report):
    if shutil.which("ocrmypdf"):
        report(tr("Starte ocrmypdf …"))
        cmd = ["ocrmypdf", "--language", lang, "--output-type", "pdfa"]
        if deskew: cmd.append("--deskew")
        if skip:   cmd.append("--skip-text")
        cmd += [src, out]
        r = report.run(cmd, text=True, errors="replace", timeout=600)
        if r.returncode not in (0, 6):
            # A silent non-zero exit used to raise RuntimeError("") — an error
            # dialog with nothing in it.
            raise RuntimeError(r.stderr.strip() or r.stdout.strip()
                               or tr('ocrmypdf beendet mit Code {p0}').format(p0=r.returncode))
        if not os.path.exists(out) or os.path.getsize(out) == 0:
            raise RuntimeError(tr("OCR hat keine Ausgabedatei erzeugt."))
        return out, tr('OCR abgeschlossen ({p0})').format(p0=lang)

    if shutil.which("tesseract"):
        return _ocr_with_tesseract(src, out, lang, deskew, skip, report)

    raise RuntimeError(tr(
        "Kein OCR-Programm gefunden.\n"
        "Installation:  pip install ocrmypdf --break-system-packages\n"
        "           oder:  sudo pacman -S tesseract tesseract-data-deu"))


def tesseract_langs():
    """Language codes tesseract actually has data for. Empty when it cannot be
    asked — the caller then falls back to the built-in list."""
    if not shutil.which("tesseract"):
        return []
    try:
        r = subprocess.run(["tesseract", "--list-langs"],
                           capture_output=True, text=True, errors="replace", timeout=20)
    except Exception:
        return []
    langs = [l.strip() for l in (r.stdout or "").splitlines()[1:] if l.strip()]
    return [l for l in langs if l != "osd"]


def _page_has_text(pdf_path, index):
    """True when this page already carries extractable text.

    An unreadable text page is not evidence that the page is an image: OCR
    would rasterize it and could discard existing text and editable forms.
    """
    try:
        with _pdfium_lock:
            doc = _open_pdf(pdf_path)
            try:
                page = doc[index]
                try:
                    textpage = page.get_textpage()
                    try:
                        return bool(textpage.get_text_range().strip())
                    finally:
                        textpage.close()
                finally:
                    page.close()
            finally:
                doc.close()
    except Exception as exc:
        raise RuntimeError(tr('Text auf Seite {p0} konnte nicht geprüft werden: {p1}')
                           .format(p0=index + 1, p1=exc)) from exc


def _has_annotations(page, index):
    """Detect interactive content before the fallback replaces a page with pixels."""
    from pypdf.generic import ArrayObject, DictionaryObject
    try:
        annots = page.get('/Annots')
        if annots is None:
            return False
        annots = annots.get_object()
        if not isinstance(annots, ArrayObject):
            raise ValueError('invalid /Annots')
        for ref in annots:
            annot = ref.get_object()
            if not isinstance(annot, DictionaryObject):
                raise ValueError('invalid annotation')
        return bool(annots)
    except Exception as exc:
        raise RuntimeError(tr('Anmerkungen auf Seite {p0} konnten nicht geprüft werden.')
                           .format(p0=index + 1)) from exc


def _ocr_with_tesseract(src, out, lang, deskew, skip, report):
    """OCR without ocrmypdf, using tesseract's own PDF renderer.

    This used to dump a .txt file and call it done, which is not what the panel
    offers — the point is a *searchable PDF*. Tesseract writes exactly that (the
    scan with an invisible text layer over it), one page at a time, so the pages
    are rendered, OCR'd and stitched back together here.
    """
    from pypdf import PdfReader, PdfWriter
    import tempfile

    available = tesseract_langs()
    missing = [p for p in lang.split("+") if available and p not in available]
    if missing:
        raise RuntimeError(tr(
            "Sprachpaket fehlt: {p0}\nVerfuegbar: {p1}\n"
            "Installation z.B.:  sudo pacman -S tesseract-data-{p0}"
        ).format(p0=", ".join(missing), p1=", ".join(available) or "—"))

    if not shutil.which('pdftoppm'):
        raise RuntimeError(tr('Benötigtes Programm nicht gefunden: {p0}').format(p0='pdftoppm'))
    done = skipped = 0
    with open(src, 'rb') as stream, \
            tempfile.TemporaryDirectory(prefix="folio_ocr_") as tmp, \
            closing(PdfWriter()) as writer:
        reader = PdfReader(stream, strict=False)
        count = len(reader.pages)
        if not count:
            raise RuntimeError(tr("Das PDF enthaelt keine Seiten."))
        for i in range(count):
            report.check()
            report(tr('OCR Seite {p0} / {p1} …').format(p0=i + 1, p1=count))
            if skip and _page_has_text(src, i):
                # Same intent as ocrmypdf --skip-text: leave pages that are
                # already searchable intact, including their form fields.
                writer.append(reader, pages=[i], import_outline=False)
                skipped += 1
                continue
            # A text-page probe does not necessarily see widget values or
            # other interactive content. Rasterizing would discard them.
            if _has_annotations(reader.pages[i], i):
                raise RuntimeError(tr(
                    'Seite {p0} enthält Anmerkungen oder Formularfelder. Die '
                    'Tesseract-Ersatzmethode würde diese entfernen; bitte '
                    'ocrmypdf verwenden oder sie vorher reduzieren oder entfernen.'
                ).format(p0=i + 1))
            png  = os.path.join(tmp, f"p{i:04d}.png")
            prefix = os.path.splitext(png)[0]
            base = os.path.join(tmp, f"o{i:04d}")
            render = ['pdftoppm', '-f', str(i + 1), '-l', str(i + 1),
                      '-r', '200', '-cropbox', '-singlefile', '-png', src, prefix]
            try:
                result = report.run(render, text=True, errors='replace', timeout=300)
            except subprocess.TimeoutExpired:
                raise RuntimeError(tr('Zeitueberschreitung bei Seite {p0}.').format(p0=i + 1))
            if result.returncode != 0 or not os.path.isfile(png):
                raise RuntimeError(tr('Seite {p0}: {p1}').format(
                    p0=i + 1, p1=(result.stderr or '').strip()[:300]
                    or tr('pdftoppm hat kein Bild erzeugt (Code {p0}).').format(p0=result.returncode)))
            report.check()
            cmd = ["tesseract", png, base, "-l", lang]
            if deskew:
                # Tesseract has no deskew, but PSM 1 runs orientation detection,
                # which is what actually helps a rotated scan.
                cmd += ["--psm", "1"]
            cmd.append("pdf")
            try:
                r = report.run(cmd, text=True, errors="replace", timeout=300)
            except subprocess.TimeoutExpired:
                raise RuntimeError(tr('Zeitueberschreitung bei Seite {p0}.').format(p0=i + 1))
            page_pdf = base + ".pdf"
            if r.returncode != 0 or not os.path.isfile(page_pdf):
                raise RuntimeError(tr('Seite {p0}: {p1}').format(
                    p0=i + 1, p1=(r.stderr or "").strip()[:300]
                    or tr('tesseract beendet mit Code {p0}').format(p0=r.returncode)))
            with open(page_pdf, 'rb') as ocr_page:
                pages = PdfReader(ocr_page, strict=False).pages
                if len(pages) != 1:
                    raise RuntimeError(tr('OCR für Seite {p0} hat nicht genau eine Seite erzeugt.')
                                       .format(p0=i + 1))
                writer.add_page(pages[0])
            os.unlink(png)
            done += 1

        if not writer.pages:
            raise RuntimeError(tr("OCR hat keine Seiten erzeugt."))
        tmp_out = os.path.join(tmp, "merged.pdf")
        with open(tmp_out, "wb") as f:
            writer.write(f)
        shutil.move(tmp_out, out)

    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise RuntimeError(tr("OCR hat keine Ausgabedatei erzeugt."))
    note = tr('OCR abgeschlossen ({p0}) — {p1} Seite(n) erkannt').format(p0=lang, p1=done)
    if skipped:
        note += tr(', {p0} bereits mit Text uebersprungen').format(p0=skipped)
    return out, note


class OcrPanel(BasePanel):
    TITLE         = "OCR -- Texterkennung"
    SUBTITLE      = "Gescannte PDFs durchsuchbar machen."

    # Pretty names for the codes tesseract reports; anything else is shown raw.
    #
    # Not run through tr(): these are a closed set of language names, not
    # sentences, and looking them up through tr()'s one flat namespace used
    # to mean "Deutsch" (a language name here) and "Deutsch" (the "switch to
    # German" menu item, in tools/i18n.py) were the same dict key. The second
    # definition silently won, so the menu item read "German" instead of
    # "Deutsch" in English mode. A (German, English) pair per code sidesteps
    # the shared namespace instead of relying on the key staying unique.
    _LANG_NAMES = {
        "deu": ("Deutsch", "German"), "eng": ("Englisch", "English"),
        "fra": ("Französisch", "French"), "spa": ("Spanisch", "Spanish"),
        "ita": ("Italienisch", "Italian"), "nld": ("Niederländisch", "Dutch"),
        "por": ("Portugiesisch", "Portuguese"), "afr": ("Afrikaans", "Afrikaans"),
        "tur": ("Türkisch", "Turkish"), "pol": ("Polnisch", "Polish"),
        "rus": ("Russisch", "Russian"),
    }

    def _lang_name(self, code):
        de, en = self._LANG_NAMES.get(code, (code, code))
        return en if get_language() == "en" else de

    def build_ui(self, layout):
        has_ocr  = shutil.which("ocrmypdf") is not None
        has_tess = shutil.which("tesseract") is not None
        langs    = tesseract_langs()
        if has_ocr:
            status = "✓  ocrmypdf"
        elif has_tess:
            # It works without ocrmypdf — say so instead of only showing a
            # missing-dependency cross, which read as "OCR is broken".
            status = tr("✓  tesseract  —  erzeugt durchsuchbare PDFs\n"
                        "○  ocrmypdf fehlt  →  optional, bringt echtes Deskew "
                        "und PDF/A:  pip install ocrmypdf --break-system-packages")
        else:
            status = tr("✗  Kein OCR-Programm  →  sudo pacman -S tesseract tesseract-data-deu")
        if has_tess:
            status += "\n" + tr('Sprachpakete: {p0}').format(p0=", ".join(langs) or "—")
        layout.addWidget(make_label(status, dim=True))

        ob = QGroupBox(tr("EINSTELLUNGEN")); ol = QVBoxLayout(ob)
        self.lang = QComboBox()
        # Only offer languages that are installed. The list was hard-coded and
        # included "fra", so picking it on a machine without that pack failed.
        for code in langs:
            name = self._lang_name(code)
            self.lang.addItem(f"{name} ({code})", code)
        if "deu" in langs and "eng" in langs:
            self.lang.addItem(tr("Deutsch + Englisch"), "deu+eng")
        if not langs:
            self.lang.addItem(tr("Deutsch (deu)"), "deu")
        idx = self.lang.findData("deu")
        if idx >= 0: self.lang.setCurrentIndex(idx)
        ol.addLayout(row(tr("Sprache:"), self.lang))
        self.deskew = QCheckBox(tr("Seiten begradigen")); self.deskew.setChecked(True); ol.addWidget(self.deskew)
        self.skip   = QCheckBox(tr("Seiten mit Text ueberspringen")); self.skip.setChecked(True); ol.addWidget(self.skip)
        layout.addWidget(ob)

        # Fortschrittsanzeige
        self.progress_lbl = make_label("", dim=True)
        layout.addWidget(self.progress_lbl)

    def _run_action(self):
        # Prep on the UI thread, then hand the work to the shared run_async().
        src  = self.require_pdf()
        out  = self.save_pdf("OCR-PDF speichern als")
        if not out: raise ValueError(tr("Kein Ausgabepfad."))
        lang   = self.lang.currentData()
        deskew = self.deskew.isChecked()
        skip   = self.skip.isChecked()
        self.progress_lbl.setText(tr("OCR läuft …"))
        self.run_async(
            lambda report: _run_ocr(src, out, lang, deskew, skip, report),
            on_done=self._ocr_done,
            on_error=self._ocr_failed,
            on_progress=self._ocr_progress,
            source_paths=(src,),
        )
        return None

    def _ocr_progress(self, msg):
        self.progress_lbl.setText(msg)
        self.log.log(msg)

    def _ocr_done(self, result):
        out_path, summary = result
        self.progress_lbl.setText(tr("Fertig."))
        self.log.log(summary)
        if out_path.endswith(".txt"):
            self.log.log(tr('Text gespeichert: {p0}').format(p0=out_path))
        else:
            self.open_result(out_path, "OCR")

    def _ocr_failed(self, exc):
        self.progress_lbl.setText(tr("Fehler."))
        self.log.log(str(exc), error=True)
