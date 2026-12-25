"""
Tools Misc.
"""
import os, time, tempfile, shutil
from PyQt6.QtWidgets import QStackedWidget
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from PIL import Image
from tools.jobs import null_progress
from tools.app_state import AppState
from tools._base import BasePanel
import pypdfium2 as pdfium
from tools.panels.colour_profile import ColourProfilePanel
from tools.panels.compress import CompressPanel
from tools.panels.crop_resize import CropResizePanel
from tools.panels.forms import FormsPanel
from tools.panels.impose import ImposePanel
from tools.panels.export_file import ExportFilePanel
from tools.panels.page_numbers import PageNumbersPanel
from tests.support import FX, _TMP, _app, _open, _pdfium_page_text, _sync_async


class PdfxPanel(ExportFilePanel):
    """The export tool with PDF/X chosen."""

    def __init__(self):
        super().__init__()
        self.format.setCurrentIndex(self.format.findData("pdfx"))


def test_panels_construct():
    """Every panel in tools/panels/ has to build.

    Discovered by walking the package rather than listed here, so a panel added
    later is covered without anyone remembering to add it — which is what this
    test did when they all lived in one module and it could read dir() of it."""
    import importlib, pkgutil
    import tools.panels

    built = []
    for mod in pkgutil.iter_modules(tools.panels.__path__):
        if mod.name.startswith("_"):
            continue                      # shared helpers, not panels
        m = importlib.import_module(f"tools.panels.{mod.name}")
        for name in dir(m):
            obj = getattr(m, name)
            if (name.endswith("Panel") and isinstance(obj, type)
                    and obj.__module__ == m.__name__):
                obj()
                built.append(name)
    assert len(built) >= 10, f"only built {sorted(built)}"
    return f"{len(built)} panels"


def test_encryption_guard():
    _open(FX["encrypted"])
    p = CropResizePanel()
    try:
        p.require_pdf(); raise AssertionError("encrypted PDF was not rejected")
    except ValueError as e:
        assert "passwortgesch" in str(e).lower()


def test_run_async_base():
    class P(BasePanel):
        def build_ui(self, layout): pass
    p = P(); res = {}; progs = []
    p.run_async(lambda report: (report("a"), report("b"), 42)[-1],
                on_done=lambda r: res.update(done=r), on_progress=progs.append,
                busy_label="x")
    assert p._async_running and not p.run_btn.isEnabled()
    for _ in range(400):
        _app.processEvents()
        if "done" in res: break
        time.sleep(0.005)
    assert res.get("done") == 42 and progs == ["a", "b"]
    assert not p._async_running and p.run_btn.isEnabled()


def test_preview_visibility_guard():
    _open(FX["color"])
    nup = CropResizePanel(); nup.nup.button.setChecked(True)
    stack = QStackedWidget(); other = QStackedWidget()
    stack.addWidget(nup); stack.addWidget(other)
    stack.setCurrentWidget(other); stack.resize(900, 600); stack.show(); _app.processEvents()
    AppState.get().current_page = 1; _app.processEvents()
    pm = nup._preview.pixmap()
    assert pm is None or pm.isNull(), "hidden preview rendered (would starve viewer scroll)"


def test_ocr_produces_a_searchable_pdf():
    """Without ocrmypdf the panel dumped a .txt file — but what it offers is a
    searchable PDF. Tesseract writes exactly that; the pages just have to be
    rendered, OCR'd and stitched back together."""
    import shutil as _sh
    from tools.panels.ocr import _run_ocr, tesseract_langs
    if not _sh.which("tesseract"):
        return "skipped — no tesseract"
    langs = tesseract_langs()
    lang = "deu" if "deu" in langs else (langs[0] if langs else None)
    if not lang:
        return "skipped — no language packs"

    tmp = tempfile.mkdtemp(dir=_TMP)
    # a "scan": an image-only PDF with no text layer
    from PIL import ImageDraw, ImageFont
    import img2pdf
    def _font(sz):
        for p in ("/usr/share/fonts/TTF/DejaVuSans.ttf",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
            if os.path.exists(p): return ImageFont.truetype(p, sz)
        return ImageFont.load_default()
    png = os.path.join(tmp, "scan.png")
    im = Image.new("RGB", (1240, 1754), "white")
    ImageDraw.Draw(im).text((100, 200), "Rechnung 4711", fill="black", font=_font(64))
    im.save(png)
    scan = os.path.join(tmp, "scan.pdf")
    with open(scan, "wb") as f: f.write(img2pdf.convert(png))
    assert not _pdfium_page_text(scan)[0], "fixture already has a text layer"

    out = os.path.join(tmp, "ocr.pdf")
    result, summary = _run_ocr(scan, out, lang, False, False, null_progress())
    assert result.endswith(".pdf"), f"OCR returned {result}, expected a PDF"
    assert os.path.isfile(result) and os.path.getsize(result) > 0
    assert len(PdfReader(result, strict=False).pages) == 1
    text = _pdfium_page_text(result)[0]
    assert "4711" in text, f"no searchable text layer (got {text!r})"

    # a language that is not installed says so, instead of failing obscurely
    bogus = [c for c in ("fra", "spa", "ita", "rus") if c not in langs]
    if bogus:
        try:
            _run_ocr(scan, os.path.join(tmp, "x.pdf"), bogus[0], False, False,
                     null_progress())
            assert False, "a missing language pack was not reported"
        except RuntimeError as e:
            assert "Sprachpaket" in str(e) or "Language pack" in str(e), str(e)
    return f"searchable PDF via tesseract ({lang})"


def test_ocr_stages_output_and_rejects_truncated_or_cancelled_results():
    from unittest.mock import patch
    from tools.jobs import Cancelled
    from tools.panels.ocr import _run_ocr

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        out = os.path.join(folder, 'existing.pdf')
        def partial(src, candidate, *args):
            shutil.copyfile(FX['single'], candidate)
            return candidate, 'done'
        def cancelled(src, candidate, *args):
            with open(candidate, 'wb') as stream:
                stream.write(b'partial')
            raise Cancelled()
        for backend, failure in ((partial, RuntimeError), (cancelled, Cancelled)):
            with open(out, 'wb') as stream:
                stream.write(b'old output')
            with patch('tools.panels.ocr._run_ocr_on', side_effect=backend):
                try:
                    _run_ocr(FX['normal'], out, 'eng', False, False, null_progress())
                except failure:
                    pass
                else:
                    raise AssertionError('failed OCR was accepted')
            with open(out, 'rb') as stream:
                assert stream.read() == b'old output'


def test_ocrmypdf_uses_cancellable_subprocess_runner():
    from subprocess import CompletedProcess
    from unittest.mock import patch
    from tools.panels.ocr import _run_ocr_on

    class Report:
        def __init__(self): self.commands = []
        def __call__(self, message): pass
        def run(self, cmd, **kwargs):
            self.commands.append(cmd)
            shutil.copyfile(FX['single'], cmd[-1])
            return CompletedProcess(cmd, 0, '', '')

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        out = os.path.join(folder, 'output.pdf')
        report = Report()
        with patch('tools.panels.ocr.shutil.which', return_value='/usr/bin/ocrmypdf'):
            result, _ = _run_ocr_on(FX['single'], out, 'eng', False, True, report)
        assert result == out
        assert report.commands and report.commands[0][0] == 'ocrmypdf'


def test_ocr_fallback_names_missing_poppler_program():
    from unittest.mock import patch
    from tools.panels.ocr import _ocr_with_tesseract

    for missing in ('pdftoppm',):
        with patch('tools.panels.ocr.tesseract_langs', return_value=['eng']), \
             patch('tools.panels.ocr.shutil.which',
                   side_effect=lambda name: None if name == missing else '/usr/bin/' + name):
            try:
                _ocr_with_tesseract(FX['single'], 'unused.pdf', 'eng', False, False, null_progress())
            except RuntimeError as exc:
                assert missing in str(exc)
            else:
                raise AssertionError('missing program was not reported')


def test_ocr_fallback_preserves_skipped_page_form_without_rendering():
    from unittest.mock import patch
    from tools.panels.ocr import _ocr_with_tesseract

    class Report:
        def __call__(self, message): pass
        def check(self): pass
        def run(self, *args, **kwargs):
            raise AssertionError('a skipped page was rendered or sent to OCR')

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        source = os.path.join(folder, 'form.pdf')
        output = os.path.join(folder, 'output.pdf')
        doc = canvas.Canvas(source, pagesize=A4)
        doc.drawString(40, 750, 'Searchable page')
        doc.acroForm.textfield(name='customer', value='Alice', x=40, y=680,
                               width=120, height=20)
        doc.showPage()
        doc.save()
        with patch('tools.panels.ocr.tesseract_langs', return_value=['eng']), \
             patch('tools.panels.ocr.shutil.which', return_value='/usr/bin/pdftoppm'):
            _ocr_with_tesseract(source, output, 'eng', False, True, Report())
        fields = PdfReader(output).get_fields()
        assert fields['customer'].get('/V') == 'Alice'


def test_ocr_fallback_refuses_to_rasterize_unskipped_form_fields():
    from unittest.mock import patch
    from tools.panels.ocr import _run_ocr

    class Report:
        def __call__(self, _message): pass
        def check(self): pass
        def run(self, *args, **kwargs):
            raise AssertionError('OCR started before checking for form fields')

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        source = os.path.join(folder, 'form.pdf')
        out = os.path.join(folder, 'output.pdf')
        doc = canvas.Canvas(source, pagesize=A4)
        doc.acroForm.textfield(name='customer', value='Alice', x=40, y=680,
                               width=120, height=20)
        doc.showPage()
        doc.save()
        with open(out, 'wb') as stream:
            stream.write(b'old output')
        def which(name):
            return None if name == 'ocrmypdf' else '/usr/bin/' + name
        with patch('tools.panels.ocr.tesseract_langs', return_value=['eng']), \
             patch('tools.panels.ocr.shutil.which', side_effect=which), \
             patch('tools.panels.ocr._page_has_text', return_value=False):
            try:
                _run_ocr(source, out, 'eng', False, True, Report())
            except RuntimeError as exc:
                assert 'Formularfelder' in str(exc) and 'Seite 1' in str(exc)
            else:
                raise AssertionError('editable form fields were silently removed')
        with open(out, 'rb') as stream:
            assert stream.read() == b'old output'


def test_ocr_rejects_cropped_page_with_annotations_before_coordinate_change():
    import pikepdf
    from unittest.mock import patch
    from tools.panels.ocr import _run_ocr

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        original = os.path.join(folder, 'original.pdf')
        src = os.path.join(folder, 'cropped.pdf')
        out = os.path.join(folder, 'output.pdf')
        doc = canvas.Canvas(original, pagesize=A4)
        doc.acroForm.textfield(name='customer', value='Alice', x=40, y=680,
                               width=120, height=20)
        doc.showPage()
        doc.save()
        with pikepdf.open(original) as pdf:
            pdf.pages[0].obj['/CropBox'] = pikepdf.Array([20, 20, 500, 800])
            pdf.save(src)
        with open(out, 'wb') as stream:
            stream.write(b'old output')
        with patch('tools.panels.ocr._run_ocr_on') as run:
            try:
                _run_ocr(src, out, 'eng', False, True, null_progress())
            except ValueError as exc:
                assert 'zugeschnittene Seite' in str(exc)
            else:
                raise AssertionError('cropped form coordinates were silently changed')
            run.assert_not_called()
        with open(out, 'rb') as stream:
            assert stream.read() == b'old output'


def test_ocr_fallback_refuses_to_discard_link_annotations():
    import pikepdf
    from tools.panels.ocr import _has_annotations

    path = os.path.join(_TMP, 'ocr_link.pdf')
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        page.obj['/Annots'] = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link,
            Rect=pikepdf.Array([10, 10, 40, 40])))])
        pdf.save(path)
    with open(path, 'rb') as stream:
        assert _has_annotations(PdfReader(stream).pages[0], 0)


def test_ocr_cancel_during_page_render_preserves_destination():
    from unittest.mock import patch
    from tools.jobs import Cancelled
    from tools.panels.ocr import _run_ocr

    class Report:
        def __call__(self, message): pass
        def check(self): pass
        def run(self, cmd, **kwargs):
            assert cmd[0] == 'pdftoppm'
            raise Cancelled()

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        out = os.path.join(folder, 'output.pdf')
        with open(out, 'wb') as stream:
            stream.write(b'old output')
        def which(name):
            return None if name == 'ocrmypdf' else '/usr/bin/' + name
        with patch('tools.panels.ocr.tesseract_langs', return_value=['eng']), \
             patch('tools.panels.ocr.shutil.which', side_effect=which):
            try:
                _run_ocr(FX['single'], out, 'eng', False, False, Report())
            except Cancelled:
                pass
            else:
                raise AssertionError('cancelled render continued')
        with open(out, 'rb') as stream:
            assert stream.read() == b'old output'


def test_ocr_skip_text_check_failure_preserves_existing_output():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.panels.ocr import _run_ocr

    class Report:
        def __call__(self, message): pass
        def check(self): pass
        def run(self, *args, **kwargs):
            raise AssertionError('OCR started after the text check failed')

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        out = os.path.join(folder, 'output.pdf')
        with open(out, 'wb') as stream:
            stream.write(b'old output')
        def which(name):
            return None if name == 'ocrmypdf' else '/usr/bin/' + name
        original_close = PdfWriter.close
        closed = []
        def close(writer):
            closed.append(writer)
            original_close(writer)
        with patch('tools.panels.ocr.tesseract_langs', return_value=['eng']), \
             patch('tools.panels.ocr.shutil.which', side_effect=which), \
             patch('tools.panels.ocr._open_pdf', side_effect=OSError('unreadable')), \
             patch.object(PdfWriter, 'close', close):
            try:
                _run_ocr(FX['single'], out, 'eng', False, True, Report())
            except RuntimeError as exc:
                assert 'Seite 1' in str(exc) and 'unreadable' in str(exc)
            else:
                raise AssertionError('failed text check was treated as a scan')
        assert len(closed) == 1
        with open(out, 'rb') as stream:
            assert stream.read() == b'old output'


def test_ocr_rejects_multipage_result_for_one_input_page():
    from unittest.mock import patch
    from types import SimpleNamespace
    from pypdf import PdfWriter
    from tools.panels.ocr import _run_ocr

    class Report:
        def __call__(self, message): pass
        def check(self): pass
        def run(self, command, **kwargs):
            if command[0] == 'pdftoppm':
                with open(command[-1] + '.png', 'wb') as image:
                    image.write(b'placeholder')
            else:
                writer = PdfWriter()
                writer.add_blank_page(100, 100)
                writer.add_blank_page(100, 100)
                writer.write(command[2] + '.pdf')
                writer.close()
            return SimpleNamespace(returncode=0, stderr='')

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        out = os.path.join(folder, 'output.pdf')
        with open(out, 'wb') as stream:
            stream.write(b'old output')
        def which(name):
            return None if name == 'ocrmypdf' else '/usr/bin/' + name
        with patch('tools.panels.ocr.tesseract_langs', return_value=['eng']), \
             patch('tools.panels.ocr.shutil.which', side_effect=which):
            try:
                _run_ocr(FX['single'], out, 'eng', False, False, Report())
            except RuntimeError as exc:
                assert 'Seite 1' in str(exc)
            else:
                raise AssertionError('multi-page OCR result was accepted')
        with open(out, 'rb') as stream:
            assert stream.read() == b'old output'


def _plain_render_ink(path, page=0, scale=1):
    """Dark pixels with form rendering OFF — what actually goes on paper."""
    d = pdfium.PdfDocument(path)
    im = d[page].render(scale=scale).to_pil().convert("L"); d.close()
    return sum(1 for v in im.get_flattened_data() if v < 128)


def test_form_flatten_keeps_the_filled_values():
    """"Reduzieren (fuer Druck)" used to be `del page["/Annots"]`, which deletes
    the widget annotations — and the widget is where the value is *drawn*. The
    value stayed in the AcroForm dictionary, so the file still looked filled to
    anything inspecting fields, while the page printed blank. Ticking the box
    that says "for printing" produced an empty form."""
    from PyQt6.QtWidgets import QLineEdit
    src = os.path.join(_TMP, "form_src.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    c.setFont("Helvetica", 14); c.drawString(60, 700, "Name:")
    c.acroForm.textfield(name="name", x=140, y=694, width=300, height=22,
                         borderStyle="inset", forceBorder=True, value="")
    c.showPage(); c.save()
    empty_ink = _plain_render_ink(src)

    _open(src)
    p = FormsPanel(); _sync_async(p); p.log.log = lambda *a, **k: None
    p._load()
    for w in p._fields.values():
        if isinstance(w, QLineEdit): w.setText("MAX MUSTERMANN")
    p.flatten.setChecked(True)
    out = os.path.join(_TMP, "form_flat.pdf")
    p.save_pdf = lambda *a, **k: out
    p.open_result = lambda *a, **k: None
    p._run_action()

    assert _plain_render_ink(out) > empty_ink, \
        "the flattened form prints blank — the typed value was lost"
    r = PdfReader(out)
    assert "/Annots" not in r.pages[0], "widgets are still interactive"
    assert "/AcroForm" not in r.trailer["/Root"], "the form was not flattened"


def test_form_buttons_preserve_checkbox_export_values_and_radio_choices():
    import pikepdf
    from PyQt6.QtWidgets import QCheckBox, QComboBox

    original = os.path.join(_TMP, "form_button_original.pdf")
    src = os.path.join(_TMP, "form_button_custom.pdf")
    c = canvas.Canvas(original, pagesize=A4)
    c.acroForm.checkbox(name="approved", checked=True, x=100, y=700)
    c.acroForm.radio(name="colour", value="Red", selected=True, x=100, y=650)
    c.acroForm.radio(name="colour", value="Blue", selected=False, x=140, y=650)
    c.showPage(); c.save()
    with pikepdf.open(original) as pdf:
        checkbox = next(a for a in pdf.pages[0].Annots if a.get("/T") == "approved")
        normal = checkbox.AP.N
        normal["/Approved"] = normal["/Yes"]
        del normal["/Yes"]
        checkbox.V = pikepdf.Name("/Approved")
        checkbox.AS = pikepdf.Name("/Approved")
        pdf.save(src)

    _open(src)
    panel = FormsPanel(); _sync_async(panel)
    panel.log.log = lambda *_args, **_kwargs: None
    panel.open_result = lambda *_args: None
    out = os.path.join(_TMP, "form_button_result.pdf")
    panel.save_pdf = lambda *_args: out
    try:
        panel._load()
        checkbox, radio = panel._fields["approved"], panel._fields["colour"]
        assert isinstance(checkbox, QCheckBox) and checkbox.isChecked()
        assert isinstance(radio, QComboBox) and radio.currentData() == "/Red"
        radio.setCurrentIndex(radio.findData("/Blue"))
        panel.flatten.setChecked(False)
        panel._run_action()
        reader = PdfReader(out)
        result = reader.get_fields()
        assert result["approved"]["/V"] == "/Approved"
        assert result["colour"]["/V"] == "/Blue"
        annotations = [item.get_object() for item in reader.pages[0]["/Annots"]]
        assert annotations[0]["/AS"] == "/Approved"
        assert [item["/AS"] for item in annotations[1:]] == ["/Off", "/Blue"]
        checkbox.setChecked(False)
        panel._run_action()
        assert PdfReader(out).get_fields()["approved"]["/V"] == "/Off"
    finally:
        panel.deleteLater(); _app.processEvents()


def test_form_choices_use_export_values_and_leave_read_only_fields_alone():
    from PyQt6.QtWidgets import QComboBox
    src = os.path.join(_TMP, "form_choices.pdf")
    out = os.path.join(_TMP, "form_choices_result.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    c.acroForm.choice(name="language", value="de", x=100, y=700,
                      options=[("Deutsch", "de"), ("English", "en")])
    c.acroForm.choice(name="custom", value="One", x=100, y=650,
                      fieldFlags="combo edit", options=["One", "Two"])
    c.acroForm.textfield(name="locked", value="keep", x=100, y=600,
                         fieldFlags="readOnly")
    c.showPage(); c.save()
    _open(src)
    panel = FormsPanel(); _sync_async(panel)
    panel.log.log = lambda *_args, **_kwargs: None
    panel.open_result = lambda *_args: None
    panel.save_pdf = lambda *_args: out
    try:
        panel._load()
        language, custom = panel._fields["language"], panel._fields["custom"]
        assert isinstance(language, QComboBox)
        assert language.currentText() == "Deutsch" and language.currentData() == "de"
        assert "locked" not in panel._fields
        language.setCurrentIndex(language.findData("en"))
        custom.setEditText("A custom value")
        panel.flatten.setChecked(False)
        panel._run_action()
        reader = PdfReader(out)
        result = reader.get_fields()
        assert result["language"]["/V"] == "en"
        assert result["custom"]["/V"] == "A custom value"
        assert result["locked"]["/V"] == "keep"
        widget = next(item.get_object() for item in reader.pages[0]["/Annots"]
                      if item.get_object().get("/T") == "language")
        appearance = widget["/AP"]["/N"].get_object().get_data()
        assert b"English" in appearance or b"456e676c697368" in appearance.lower()
    finally:
        panel.deleteLater(); _app.processEvents()


def test_form_multi_select_fails_instead_of_overwriting_its_values():
    import pikepdf
    from tools.panels.forms import _read_fields
    src = os.path.join(_TMP, "form_multiple_choice.pdf")
    original = os.path.join(_TMP, "form_multiple_choice_original.pdf")
    c = canvas.Canvas(original, pagesize=A4)
    c.acroForm.choice(name="colours", value="Red", x=100, y=700,
                      fieldFlags="multiSelect", options=["Red", "Blue", "Green"])
    c.showPage(); c.save()
    with pikepdf.open(original) as pdf:
        pdf.Root.AcroForm.Fields[0].V = pikepdf.Array(["Red", "Blue"])
        pdf.save(src)
    try:
        _read_fields(src, null_progress())
    except ValueError as exc:
        assert "colours" in str(exc)
    else:
        raise AssertionError("multi-selection was loaded as a single value")


def test_form_fields_remain_bound_to_the_loaded_document_view():
    from tools.i18n import tr
    src = os.path.join(_TMP, "form_context_src.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    c.acroForm.textfield(name="name", x=100, y=600, width=200, height=20)
    c.showPage(); c.save()
    state = _open(src)
    panel = FormsPanel(); _sync_async(panel)
    messages = []
    panel.log.log = lambda message, **kwargs: messages.append(message)
    try:
        panel._load()
        assert "name" in panel._fields
        context = panel._fields_context
        model = state.page_model
        model.rotations[model.order[0]] = 90
        panel.save_pdf = lambda *_: (_ for _ in ()).throw(AssertionError("save dialog opened"))
        try:
            panel._run_action()
        except ValueError as exc:
            assert tr("Das Dokument wurde geändert. Bitte Formularfelder erneut laden.") in str(exc)
        else:
            raise AssertionError("fields from an old page view were accepted")

        model.rotations.clear()
        stat = os.stat(src)
        os.utime(src, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        assert not panel._context_matches(context), "a changed source revision was accepted"

        # A late callback from the previous view cannot replace the fields of
        # the currently active document.
        _open(FX["single"])
        panel._load_done([("wrong", "/Tx", "stale")], context)
        assert "name" in panel._fields and "wrong" not in panel._fields
        assert messages[-1] == tr("Das Dokument wurde geändert. Bitte Formularfelder erneut laden.")

        # The file chooser runs an event loop too; switching there must stop
        # the job before the old data is written to either document.
        _open(src)
        panel._load()
        def switch_in_dialog(*_args):
            _open(FX["single"])
            return os.path.join(_TMP, "should_not_write.pdf")
        panel.save_pdf = switch_in_dialog
        try:
            panel._run_action()
        except ValueError:
            pass
        else:
            raise AssertionError("a tab switch during the save dialog was ignored")
    finally:
        panel.deleteLater(); _app.processEvents()


def test_form_load_reports_a_missing_source_before_job_submission():
    _open(FX["single"])
    panel = FormsPanel()
    messages = []
    panel.log.log = lambda message, **kwargs: messages.append((str(message), kwargs))
    panel.run_async = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        FileNotFoundError("snapshot disappeared"))
    try:
        panel._load()
        assert messages[-1] == ("snapshot disappeared", {"error": True})
    finally:
        panel.deleteLater(); _app.processEvents()


def test_compress_does_not_silently_change_backend_when_ghostscript_is_missing():
    from unittest.mock import patch
    from tests.support import _dispose
    from tools.panels import compress

    out = os.path.join(_TMP, "compression_missing_gs.pdf")
    with open(out, "wb") as stream:
        stream.write(b"previous result")
    with patch.object(compress, "ghostscript_binary", return_value=None):
        panel = CompressPanel()
        try:
            panel.gs_check.setChecked(True)
            panel.require_pdf = lambda: FX["normal"]
            panel.save_pdf = lambda *_: out
            panel.run_async = lambda work, **_kwargs: work(null_progress())
            with patch.object(compress, "require_ghostscript",
                              side_effect=RuntimeError("Ghostscript fehlt")):
                try:
                    panel._run_action()
                except RuntimeError as exc:
                    assert "Ghostscript" in str(exc)
                else:
                    raise AssertionError("the selected backend was silently changed")
            with open(out, "rb") as stream:
                assert stream.read() == b"previous result"
        finally:
            _dispose(panel)


def test_compress_refuses_a_damaged_result():
    """Compression is judged by the file getting smaller, which makes "lost
    content" indistinguishable from "worked well". The result is checked against
    the source before it is handed over."""
    if not shutil.which("gs"):
        return "SKIP (no ghostscript)"
    from reportlab.lib import colors
    from reportlab.lib.utils import ImageReader
    photo = os.path.join(_TMP, "cmp_photo.png")
    im = Image.new("RGB", (700, 500))
    im.putdata([((x*3) % 256, (y*7) % 256, ((x*y)//7) % 256)
                for y in range(500) for x in range(700)])
    im.save(photo)
    src = os.path.join(_TMP, "cmp_src.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    for i in range(3):
        c.drawImage(ImageReader(photo), 40, 380, 500, 380)
        c.setFillGray(0); c.setFont("Helvetica", 20)
        c.drawString(50, 300, f"Page {i+1} body text")
        c.setFillColor(colors.HexColor("#cc2244")); c.rect(50, 120, 300, 120, fill=1, stroke=0)
        c.showPage()
    c.save()
    _open(src)

    def compress(patch=None, tag="ok"):
        # The work runs on a worker now; _sync_async runs it here instead so the
        # assertions below still see it finish before they look.
        p = CompressPanel(); _sync_async(p); p.log.log = lambda *a, **k: None
        p.preset.setCurrentIndex(1); p.gs_check.setChecked(True)
        o = os.path.join(_TMP, f"cmp_{tag}.pdf")
        p.save_pdf = lambda *a, **k: o
        p.open_result = lambda *a, **k: None
        if patch is None:
            return p._run_action()
        restore = _damage_gs(patch)
        try:
            return p._run_action()
        finally:
            restore()

    # Honest compression at every preset must go through untouched.
    for i in range(4):
        p = CompressPanel(); _sync_async(p); p.log.log = lambda *a, **k: None
        p.preset.setCurrentIndex(i); p.gs_check.setChecked(True)
        o = os.path.join(_TMP, f"cmp_p{i}.pdf")
        p.save_pdf = lambda *a, **k: o
        p.open_result = lambda *a, **k: None
        p._run_action()          # must not raise
        assert len(PdfReader(o).pages) == 3

    import pikepdf
    for patch, expect in (
            (lambda pdf: pdf.pages.__delitem__(1), "Seitenzahl"),
            (lambda pdf: pdf.pages[1].contents_add(
                pikepdf.Stream(pdf, b"0 g 0 0 3000 3000 re f")), "beschaedigt")):
        try:
            compress(patch, tag="bad")
            assert False, "a damaged compression was accepted"
        except AssertionError:
            raise
        except Exception as e:
            assert expect in str(e), f"unexpected error: {e}"
    return "4 presets clean, 2 failures caught"


def _damage_gs(patch):
    """Let Ghostscript run, then corrupt its output — exit code stays 0.

    Hooked on Progress.run, not subprocess.run: the tools shell out through
    the progress object so that pressing Stop reaches the child process."""
    import pikepdf
    from tools.jobs import Progress
    real = Progress.run
    def faked(self, cmd, *a, **k):
        r = real(self, cmd, *a, **k)
        if "-o" in cmd:
            outp = cmd[cmd.index("-o") + 1]
            try:
                with pikepdf.open(outp, allow_overwriting_input=True) as pdf:
                    patch(pdf); pdf.save(outp)
            except Exception:
                pass
        return r
    Progress.run = faked
    return lambda: setattr(Progress, "run", real)


def test_output_validity():
    """Every PDF-producing tool must
    produce a valid, openable PDF — guards against silent corruption. Merging
    is covered on tools.viewer.merge instead: tools.panels.merge_split was a
    second, unregistered implementation of the same feature, never reachable
    from the sidebar, and was removed rather than kept in step by hand."""
    def out(tag): return os.path.join(_TMP, f"out_{tag}.pdf")
    def pages(path):
        return len(PdfReader(path).pages)

    from tools.multi_open import images_to_pdf_bytes
    o = out("img")
    with open(o, "wb") as file:
        file.write(images_to_pdf_bytes([FX["image"]]))
    assert pages(o) == 1, f"img2pdf expected 1, got {pages(o)}"

    # transformers on a 3-page doc -> valid output
    _open(FX["color"])
    for cls in (CompressPanel, PageNumbersPanel, ImposePanel,
                PdfxPanel, ColourProfilePanel):
        _open(FX["color"]); p = cls(); _sync_async(p)
        o = out(cls.__name__); p.save_pdf = lambda *a, **k: o
        cap = {}; p.open_result = lambda path, t="": cap.update(p=path)
        p._run_action()
        path = cap.get("p", o)
        assert os.path.exists(path) and pages(path) >= 1, f"{cls.__name__} produced no valid output"


def test_a_jpeg_keeps_only_its_main_picture():
    """A phone JPEG often hides a second picture in the same file: an HDR gain
    map or a depth image, which looks like the photo darkened and inverted.
    That attachment is not a page. A multi-page TIFF next to it still is."""
    import io
    import img2pdf
    from PIL import ImageOps
    from tools.multi_open import images_to_pdf_bytes

    def npages(data):
        return len(PdfReader(io.BytesIO(data)).pages)

    def box(data):
        page = PdfReader(io.BytesIO(data)).pages[0]
        return tuple(round(float(v), 2) for v in page.mediabox)

    tmp = tempfile.mkdtemp(dir=_TMP)
    photo = Image.new("RGB", (320, 200), (220, 40, 40))
    hidden = ImageOps.invert(photo.resize((160, 100))).point(lambda p: p // 3)
    plain = os.path.join(tmp, "plain.jpg")
    photo.save(plain, "JPEG", quality=90)
    mpo = os.path.join(tmp, "phone.jpg")
    photo.save(mpo, "MPO", quality=90, append_images=[hidden], save_all=True)
    # The fixture has to be a file img2pdf itself would split, or this test
    # passes without exercising the case.
    assert npages(img2pdf.convert(mpo)) == 2, "fixture is not a multi-picture JPEG"

    main = images_to_pdf_bytes([plain])
    opened = images_to_pdf_bytes([mpo])
    assert npages(main) == 1
    assert npages(opened) == 1, "the hidden picture became its own page"
    assert box(opened) == box(main), "kept a frame other than the main picture"

    other = Image.new("RGB", (80, 60), (10, 20, 30))
    tif = os.path.join(tmp, "scan.tif")
    other.save(tif, format="TIFF", save_all=True,
               append_images=[Image.new("RGB", (90, 70), (40, 50, 60))])
    gif = os.path.join(tmp, "anim.gif")
    other.save(gif, format="GIF", save_all=True,
               append_images=[Image.new("RGB", other.size, (40, 50, 60))],
               duration=100, loop=0)
    assert npages(images_to_pdf_bytes([tif])) == 2, "a multi-page TIFF lost a page"
    assert npages(images_to_pdf_bytes([gif])) == 2, "a multi-frame GIF lost a frame"
    # first_frame_only applies to a whole img2pdf call, so a JPEG and a TIFF
    # in one batch must not share that call.
    assert npages(images_to_pdf_bytes([mpo, tif])) == 3
    assert npages(images_to_pdf_bytes([plain, mpo])) == 2


def test_jpeg_bad_exif_rotation_does_not_prevent_opening():
    """Orientation=0 from a scanner used to make img2pdf reject an otherwise
    valid JPEG; valid turns and mirrored orientations still need to look right."""
    import io
    from tools.multi_open import images_to_pdf_bytes

    tmp = tempfile.mkdtemp(dir=_TMP)
    image = Image.new("RGB", (80, 40), (240, 30, 20))
    bad = os.path.join(tmp, "bad_exif.jpg")
    turned = os.path.join(tmp, "turned.jpg")
    mirrored = os.path.join(tmp, "mirrored.jpg")
    for path, orientation in ((bad, 0), (turned, 6), (mirrored, 2)):
        exif = image.getexif()
        exif[274] = orientation
        image.save(path, "JPEG", exif=exif)

    def page_size(data, index):
        box = PdfReader(io.BytesIO(data)).pages[index].mediabox
        return round(float(box.width)), round(float(box.height))

    output = images_to_pdf_bytes([bad, turned])
    assert len(PdfReader(io.BytesIO(output)).pages) == 2
    assert page_size(output, 0)[0] > page_size(output, 0)[1]
    assert PdfReader(io.BytesIO(output)).pages[1].get("/Rotate") == 90, \
        "a valid EXIF quarter-turn was lost"
    # A mirrored orientation must not merely be ignored to make conversion
    # succeed. Use a two-colour photo so its left/right orientation is visible.
    split = Image.new("RGB", (80, 40), (240, 30, 20))
    split.paste((20, 40, 220), (40, 0, 80, 40))
    exif = split.getexif(); exif[274] = 2
    split.save(mirrored, "JPEG", exif=exif)
    output = images_to_pdf_bytes([mirrored])
    doc = pdfium.PdfDocument(output)
    rendered = doc[0].render(scale=1).to_pil().convert("RGB")
    doc.close()
    left = rendered.getpixel((rendered.width // 4, rendered.height // 2))
    right = rendered.getpixel((rendered.width * 3 // 4, rendered.height // 2))
    assert left[2] > left[0] and right[0] > right[2], \
        "mirrored EXIF was ignored instead of applied"


def test_the_heavy_tools_hand_their_work_to_a_worker():
    """Pressing Ausführen must return to the event loop, not hold it.

    _safe_run calls _run_action on the GUI thread, so a tool that does its work
    inline freezes the window for the whole of it — measured at three minutes
    of Ghostscript on a heavy document, with no repaint, no progress and no way
    to cancel. These do the work through run_async instead, which is what the
    rest of the suite of tools already did.

    Asserted structurally rather than by timing: _run_action returns None and
    the panel is marked as having work outstanding, which together mean the
    heavy part is somewhere else."""
    from tools.panels.compress import CompressPanel
    from tools.panels.colour_profile import ColourProfilePanel
    from tools.panels.impose import ImposePanel

    _open(FX["color"])
    handed_off = []
    for cls in (CompressPanel, ColourProfilePanel, PdfxPanel,
                ImposePanel, CropResizePanel, PageNumbersPanel):
        p = cls()
        if cls is CropResizePanel:
            p.nup.button.setChecked(True)
        p.save_pdf = lambda *a, **k: os.path.join(_TMP, f"hand_{cls.__name__}.pdf")
        p.open_result = lambda *a, **k: None
        p.log.log = lambda *a, **k: None
        try:
            result = p._run_action()
        except RuntimeError as e:
            # A tool that cannot run here at all (no Ghostscript) is not what
            # this test is about.
            if "Ghostscript" in str(e):
                continue
            raise
        assert result is None, \
            f"{cls.__name__}._run_action did the work inline (returned {result!r})"
        assert getattr(p, "_async_running", False), \
            f"{cls.__name__} returned None without starting a job"
        handed_off.append(cls.__name__)
        from tools.jobs import cancel_owner
        cancel_owner(p)
    assert len(handed_off) >= 3, f"only {handed_off} were checked"
    return ", ".join(handed_off)


def test_special_cases_are_reported_rather_than_dumped():
    """A tool that cannot do its job must say why, not print a traceback.

    Measured across all thirteen tools: an output path that cannot be written —
    a read-only stick, a full disk, a folder that is gone — produced a
    traceback from eight of them, because "cannot write the file" reached
    _safe_run as an unexpected exception like any other. A document with no
    pages produced "Accessing nonexistent PDF page number" from one tool and
    "Failed to load document (PDFium: Success)" from another.

    Neither is a bug in this application and neither is helped by a traceback."""
    from tools.shell.window import TOOLS
    import pikepdf

    zero = os.path.join(_TMP, "edge_zero.pdf")
    with pikepdf.new() as pdf:
        pdf.save(zero)
    ro_dir = os.path.join(_TMP, "edge_readonly")
    os.makedirs(ro_dir, exist_ok=True)

    def sweep(label, src, out_path):
        dumped = []
        for name, cls in [*TOOLS, ("PDF/X", PdfxPanel)]:
            _open(src)
            p = cls(); _sync_async(p)
            p.save_pdf = lambda *a, **k: out_path
            p.save_dir = lambda *a, **k: os.path.dirname(out_path)
            p.open_result = lambda *a, **k: None
            said = []
            p.log.log = lambda m, *a, **k: said.append(str(m))
            p._safe_run()
            if any("Traceback" in m for m in said):
                dumped.append(name)
            p.deleteLater()
        _app.processEvents()
        assert not dumped, f"{label}: traceback shown by {dumped}"

    sweep("a document with no pages", zero, os.path.join(_TMP, "edge_z_out.pdf"))

    os.chmod(ro_dir, 0o500)
    try:
        sweep("an output path that cannot be written",
              FX["normal"], os.path.join(ro_dir, "out.pdf"))
    finally:
        os.chmod(ro_dir, 0o700)
    return f"{len(TOOLS)} tools, both cases reported as messages"


def test_plugin_discovery_tolerates_missing_or_unreadable_directory():
    from unittest.mock import patch
    from tools.plugin_manager import discover_plugins

    with tempfile.TemporaryDirectory() as root:
        missing = os.path.join(root, "plugins")
        assert discover_plugins(missing) == []
        assert not os.path.exists(missing)
        with patch("tools.plugin_manager.os.listdir", side_effect=PermissionError("denied")):
            assert discover_plugins(root) == []


def test_plugin_manager_refresh_does_not_execute_plugin_modules():
    from unittest.mock import patch
    import tools.plugin_manager as plugins

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        marker = os.path.join(root, 'executed')
        with open(os.path.join(root, 'tool.py'), 'w') as stream:
            stream.write('open(%r, "w").write("executed")\n' % marker)
        with patch.object(plugins, 'PLUGIN_DIR', root):
            panel = plugins.PluginManagerPanel()
            try:
                panel._refresh()
                assert panel.plugin_list.count() == 1
                panel.plugin_list.setCurrentRow(0)
                assert 'tool.py' in panel.detail.toPlainText()
                panel._refresh()
                assert not panel.detail.toPlainText()
                assert not os.path.exists(marker)
            finally:
                panel.close()
                panel.deleteLater()
                _app.processEvents()
        plugins.discover_plugins(root)
        assert os.path.exists(marker)


def test_partial_temp_allocation_is_cleaned_up():
    from unittest.mock import patch
    import pikepdf
    from pikepdf import Array, Name
    from tools.panels import _imposition, grayscale, pdfx

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        original_mkstemp = tempfile.mkstemp

        def verify(operation):
            calls = []

            def failing_mkstemp(*args, **kwargs):
                if calls:
                    raise OSError('temporary storage full')
                kwargs['dir'] = root
                result = original_mkstemp(*args, **kwargs)
                calls.append(result[1])
                return result

            with patch('tempfile.mkstemp', side_effect=failing_mkstemp):
                try:
                    operation()
                except OSError:
                    pass
                else:
                    raise AssertionError('allocation failure was ignored')
            assert calls and not os.path.exists(calls[0])

        with pikepdf.Pdf.new() as document:
            page = document.add_blank_page()
            page.obj[Name('/Annots')] = Array()
            verify(lambda: _imposition._flatten_annots(document))
        verify(lambda: grayscale._grey_vector('gs', 'source.pdf', 'out.pdf',
                                               {0}, 1, null_progress()))
        with patch.object(pdfx, 'require_ghostscript', return_value='gs'), \
             patch.object(pdfx, '_conversion_reason', return_value='conversion required'):
            verify(lambda: pdfx._export_pdfx_staged('source.pdf', 'out.pdf',
                                                    'profile.icc', '', '', 300,
                                                    'x4', null_progress()))


def test_plugin_replacement_stages_before_replacing_existing_file():
    from unittest.mock import patch
    from tools.plugin_manager import _install_plugin

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        source = os.path.join(root, 'new.py')
        target = os.path.join(root, 'plugins', 'tool.py')
        os.mkdir(os.path.dirname(target))
        with open(source, 'w') as stream:
            stream.write('new plugin')
        with open(target, 'w') as stream:
            stream.write('old plugin')

        def partial_copy(_source, candidate):
            with open(candidate, 'w') as stream:
                stream.write('incomplete')
            raise OSError('disk full')

        with patch('tools.plugin_manager.shutil.copy2', side_effect=partial_copy):
            try:
                _install_plugin(source, target)
            except OSError:
                pass
            else:
                raise AssertionError('failed plugin copy was accepted')
        with open(target) as stream:
            assert stream.read() == 'old plugin'
        assert os.listdir(os.path.dirname(target)) == ['tool.py']
        _install_plugin(source, target)
        with open(target) as stream:
            assert stream.read() == 'new plugin'


def test_plugin_install_asks_before_replacing_dangling_symlink():
    from unittest.mock import patch
    from PyQt6.QtWidgets import QMessageBox
    import tools.plugin_manager as plugins

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        source_dir = os.path.join(root, 'source')
        plugin_dir = os.path.join(root, 'plugins')
        os.mkdir(source_dir)
        os.mkdir(plugin_dir)
        source = os.path.join(source_dir, 'tool.py')
        with open(source, 'w') as stream:
            stream.write('pass')
        target = os.path.join(plugin_dir, 'tool.py')
        os.symlink(os.path.join(root, 'missing'), target)
        with patch.object(plugins, 'PLUGIN_DIR', plugin_dir), \
             patch.object(plugins, 'discover_plugins', return_value=[]), \
             patch.object(plugins.QFileDialog, 'getOpenFileName', return_value=(source, '')), \
             patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as ask:
            panel = plugins.PluginManagerPanel()
            try:
                panel._install()
                ask.assert_called_once()
                assert os.path.islink(target)
            finally:
                panel.close()
                panel.deleteLater()
                _app.processEvents()


def test_form_flatten_refuses_an_incomplete_page_comparison():
    from tools.panels import forms

    readings = iter(([10, 20], [10]))
    original = forms._plain_ink
    forms._plain_ink = lambda _path: next(readings)
    try:
        with tempfile.TemporaryDirectory() as directory:
            try:
                forms._flatten_form(FX["normal"], os.path.join(directory, "out.pdf"), False)
            except RuntimeError:
                pass
            else:
                raise AssertionError("a missing page passed form verification")
    finally:
        forms._plain_ink = original


def test_form_flatten_refuses_widget_left_behind_despite_increased_ink():
    import pikepdf
    from unittest.mock import patch
    from tools.panels import forms

    with tempfile.TemporaryDirectory(dir=_TMP) as directory:
        source = os.path.join(directory, "missing_appearance.pdf")
        output = os.path.join(directory, "flattened.pdf")
        c = canvas.Canvas(source, pagesize=A4)
        c.acroForm.textfield(name="name", value="Alice", x=50, y=50, width=100, height=20)
        c.showPage(); c.save()
        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            del pdf.pages[0].Annots[0]["/AP"]
            pdf.save(source)
        with patch.object(forms, "_plain_ink", side_effect=([10], [20])):
            try:
                forms._flatten_form(source, output, True)
            except RuntimeError:
                pass
            else:
                raise AssertionError("a widget without an appearance was accepted")
        assert not os.path.exists(output)


def test_form_flatten_failure_preserves_existing_destination():
    from tools.panels import forms

    with tempfile.TemporaryDirectory() as directory:
        src, out = (os.path.join(directory, name) for name in ("form.pdf", "out.pdf"))
        c = canvas.Canvas(src, pagesize=A4)
        c.acroForm.textfield(name="name", x=50, y=50, width=100, height=20)
        c.showPage(); c.save()
        with open(out, "wb") as file:
            file.write(b"existing output")
        original = forms._flatten_form
        def fail_after_writing(_filled, candidate, has_values):
            with open(candidate, "wb") as file:
                file.write(b"damaged output")
            raise RuntimeError("verification failed")
        forms._flatten_form = fail_after_writing
        try:
            try:
                forms._fill_form(src, out, {"name": "test"}, True, null_progress())
            except RuntimeError:
                pass
            else:
                raise AssertionError("verification failure was swallowed")
            with open(out, "rb") as file:
                assert file.read() == b"existing output"
        finally:
            forms._flatten_form = original


def test_form_cancellation_before_publication_preserves_destination():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.jobs import Cancelled
    from tools.panels import forms

    class Stopped:
        def __call__(self, _message): pass
        def check(self): raise Cancelled()

    with tempfile.TemporaryDirectory() as directory:
        src, out = (os.path.join(directory, name) for name in ("form.pdf", "out.pdf"))
        c = canvas.Canvas(src, pagesize=A4)
        c.acroForm.textfield(name="name", x=50, y=50, width=100, height=20)
        c.showPage(); c.save()
        with open(out, "wb") as file:
            file.write(b"existing output")
        original_close = PdfWriter.close
        closed = []
        def close(writer):
            closed.append(writer)
            original_close(writer)
        with patch.object(PdfWriter, 'close', close):
            try:
                forms._fill_form(src, out, {"name": "test"}, False, Stopped())
            except Cancelled:
                pass
            else:
                raise AssertionError("cancelled form was published")
        assert len(closed) == 1
        with open(out, "rb") as file:
            assert file.read() == b"existing output"


def test_compression_and_pdfx_preserve_destination_on_failure_or_cancel():
    from unittest.mock import patch
    from tools.jobs import Cancelled
    from tools.panels import compress, pdfx

    class Stopped:
        def check(self): raise Cancelled()

    with tempfile.TemporaryDirectory() as directory:
        out = os.path.join(directory, "output.pdf")
        for module, name, invoke, result in (
                (compress, "_compress_staged",
                 lambda report: compress._compress(FX["normal"], out, "/prepress", True, report),
                 (None, 100, 50)),
                (pdfx, "_export_pdfx_staged",
                 lambda report: pdfx._export_pdfx(FX["normal"], out, None, "", "", 300, "x4", report),
                 (None, [], None, "PDF/X-4"))):
            for failure in (RuntimeError, Cancelled):
                with open(out, "wb") as file:
                    file.write(b"existing output")

                def staged(_src, candidate, *_args):
                    with open(candidate, "wb") as file:
                        file.write(b"candidate")
                    if failure is RuntimeError:
                        raise RuntimeError("conversion failed")
                    return result

                report = null_progress() if failure is RuntimeError else Stopped()
                with patch.object(module, name, side_effect=staged):
                    try:
                        invoke(report)
                    except failure:
                        pass
                    else:
                        raise AssertionError("failed or cancelled output was published")
                with open(out, "rb") as file:
                    assert file.read() == b"existing output"

