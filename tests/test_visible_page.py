"""Tools must use the page on screen, not the sheet a crop left hidden behind it."""
import os
from pypdf import PdfReader
import pikepdf
import pypdfium2 as pdfium
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4

from tools.jobs import null_progress
from tools.app_state import AppState
from tools.pagebox import displayed_size
from tools.panels.page_numbers import PageNumbersPanel
from tools.panels.preflight import _preflight
from tools.export import export_document, export_formats
from tools.printing.spool import _place_on_sheet, _scale_pages, FIT
from tests.support import (FX, _TMP, _open, _app, _open_single_view,
                           _sync_async, _wait_for)


def _cropped(name, rotate=0, bar=False):
    """A4, red everywhere, a magenta window, optionally turned.

    `bar` paints a black strip along the file-bottom of the window, which a
    viewer shows on the left once the page is rotated 90 degrees.
    """
    path = os.path.join(_TMP, name + ".pdf")
    W, H = A4
    x0, y0, x1, y1 = 180.0, 250.0, 420.0, 560.0
    c = canvas.Canvas(path, pagesize=A4)
    c.setFillColorRGB(1, 0, 0)
    c.rect(0, 0, W, H, fill=1, stroke=0)
    c.setFillColorRGB(1, 0, 1)
    c.rect(x0, y0, x1 - x0, y1 - y0, fill=1, stroke=0)
    if bar:
        c.setFillColorRGB(0, 0, 0)
        c.rect(x0, y0, x1 - x0, 22, fill=1, stroke=0)
    c.showPage()
    c.save()
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].CropBox = [x0, y0, x1, y1]
        if rotate:
            pdf.pages[0].Rotate = rotate
        pdf.save(path)
    return path


def _render(path):
    doc = pdfium.PdfDocument(path)
    try:
        page = doc[0]
        return (page.get_width(), page.get_height()), page.render(scale=1).to_pil().convert("RGB")
    finally:
        doc.close()


def _hidden_is_back(counts):
    """The hidden page coming back is a field of red. A one-pixel seam where
    the two fills meet is the crop boundary, not that page."""
    red = counts.get("red", 0)
    return red > counts.get("magenta", 0) * 0.05


def test_subpoint_crop_is_respected_and_materialized():
    from tools.pagebox import materialize_visible

    source = os.path.join(_TMP, 'subpoint_crop.pdf')
    output = os.path.join(_TMP, 'subpoint_materialized.pdf')
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(100, 100))
        page.obj['/CropBox'] = pikepdf.Array([10, 0, 10.5, 100])
        pdf.save(source)
    with pikepdf.open(source) as pdf:
        assert displayed_size(pdf.pages[0]) == (0.5, 100.0)
    assert materialize_visible(source, output)
    with pikepdf.open(output) as pdf:
        assert displayed_size(pdf.pages[0]) == (0.5, 100.0)

    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        pdf.pages[0].obj['/CropBox'] = pikepdf.Array([0.5, 0, 100, 100])
        pdf.save(source)
    assert materialize_visible(source, output)
    with pikepdf.open(output) as pdf:
        assert displayed_size(pdf.pages[0]) == (99.5, 100.0)


def _counts(img):
    c = {}
    w, h = img.size
    for y in range(0, h, 3):
        for x in range(0, w, 3):
            r, g, b = img.getpixel((x, y))[:3]
            if r > 180 and g < 70 and b < 70:
                k = "red"
            elif r > 170 and b > 170 and g < 90:
                k = "magenta"
            elif max(r, g, b) < 50:
                k = "black"
            elif min(r, g, b) > 225:
                k = "white"
            else:
                k = "other"
            c[k] = c.get(k, 0) + 1
    return c


def _dark_side(img):
    w, h = img.size
    pts = [(x, y) for y in range(0, h, 2) for x in range(0, w, 2)
           if max(img.getpixel((x, y))) < 60]
    if len(pts) < 4:
        return "none"
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    edges = {"left": cx / w, "right": (w - cx) / w,
             "top": cy / h, "bottom": (h - cy) / h}
    return min(edges, key=edges.get)


def _numbers(src, name):
    _open(src)
    p = PageNumbersPanel()
    p.log.log = lambda *a, **k: None
    p.pos.setCurrentIndex(0)          # bottom centre
    p.prefix.setText("NN")
    p.font_spin.setValue(28)
    out = os.path.join(_TMP, name + ".pdf")
    p.save_pdf = lambda *a, **k: out
    p.open_result = lambda *a, **k: None
    _sync_async(p)
    p._run_action()
    return out


def test_page_numbers_land_on_the_page_that_is_shown():
    """A number placed from the MediaBox sat in the margin Acrobat had hidden,
    and on a rotated page "bottom" was the bottom of the unturned file."""
    cropped = _cropped("nums_crop")
    out = _numbers(cropped, "nums_crop_out")
    _size, img = _render(out)
    assert _dark_side(img) == "bottom", f"the number is {_dark_side(img)}, not at the bottom"
    assert "red" not in _counts(img), "the hidden page came back with the number"

    turned = _cropped("nums_rot", rotate=90)
    out = _numbers(turned, "nums_rot_out")
    _size, img = _render(out)
    assert _dark_side(img) == "bottom", (
        f"on a rotated page the number landed {_dark_side(img)}, not at the bottom")


def test_page_numbers_preserve_destination_if_write_fails():
    from unittest.mock import patch
    from pypdf import PdfWriter

    _open(FX["normal"])
    panel = PageNumbersPanel()
    out = os.path.join(_TMP, "page_numbers_existing.pdf")
    panel.save_pdf = lambda *_args: out
    panel.open_result = lambda *_args: None
    _sync_async(panel)
    with open(out, "wb") as file:
        file.write(b"existing output")

    def fail(_writer, stream):
        stream.write(b"partial output")
        raise OSError("disk write failed")

    with patch.object(PdfWriter, "write", fail):
        try:
            panel._run_action()
        except OSError:
            pass
        else:
            raise AssertionError("write failure was swallowed")
    with open(out, "rb") as file:
        assert file.read() == b"existing output"


def test_page_numbering_cancelled_after_write_preserves_destination():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.jobs import Cancelled
    from tools.panels.page_numbers import _number_pages

    class Progress:
        cancelled = False

        def check(self):
            if self.cancelled:
                raise Cancelled()

        def __call__(self, _message):
            pass

    progress = Progress()
    out = os.path.join(_TMP, "page_numbers_cancelled.pdf")
    with open(out, "wb") as stream:
        stream.write(b"existing output")
    original_write = PdfWriter.write

    def cancel_after_write(writer, stream):
        result = original_write(writer, stream)
        progress.cancelled = True
        return result

    with patch.object(PdfWriter, "write", cancel_after_write):
        try:
            _number_pages(FX["normal"], out, (0, 1, 10, 20, 0, "", ""), progress)
        except Cancelled:
            pass
        else:
            raise AssertionError("cancelled numbering was published")
    with open(out, "rb") as stream:
        assert stream.read() == b"existing output"


def test_page_numbering_closes_writer_if_view_assembly_is_cancelled():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.jobs import Cancelled
    from tools.panels.page_numbers import _number_pages

    class Progress:
        checks = 0
        def check(self):
            self.checks += 1
            if self.checks == 2:
                raise Cancelled()
        def __call__(self, _message): pass

    original_close = PdfWriter.close
    closed = []
    def close(writer):
        closed.append(writer)
        original_close(writer)

    with patch.object(PdfWriter, 'close', close):
        try:
            _number_pages(FX['normal'], os.path.join(_TMP, 'cancel_assembly.pdf'),
                          (0, 1, 10, 20, 0, '', ''), Progress())
        except Cancelled:
            pass
        else:
            raise AssertionError('cancelled assembly continued')
    assert len(closed) == 1


def test_page_numbers_preview_updates_the_open_page_without_exporting():
    """Option edits stamp the visible page and clearing the tool removes it."""
    vp, single = _open_single_view(FX["normal"])
    panel = PageNumbersPanel()
    try:
        def pixels():
            image = single._view.grab().toImage()
            bits = image.bits(); bits.setsize(image.sizeInBytes())
            return bytes(bits)

        base = pixels()
        render_gen = single._render_gen
        panel.prefix.setText("PREVIEW ")
        panel.suffix.setText(" / {gesamt}")
        panel.font_spin.setValue(36)
        panel.show(); _app.processEvents()
        assert pixels() != base, "the page still shows only its source content"
        assert single._number_status.isVisible()
        assert "PREVIEW 1 / 5" in single._number_status.text()
        assert single._render_gen == render_gen, "typing started a PDF render"

        panel.pos.setCurrentIndex(3)
        _app.processEvents()
        assert pixels() != base, "moving the stamp removed it"
        panel.skip_spin.setValue(1)
        _app.processEvents()
        assert pixels() == base, "a skipped page still shows a stamp"

        # Opening the result must show its baked-in numbers once, not the
        # result page plus the still-active preview overlay.
        panel.skip_spin.setValue(0)
        out = os.path.join(_TMP, "number_preview_output.pdf")
        panel.save_pdf = lambda *_: out
        panel.open_result = lambda path, _title: AppState.get().open_pdf(path)
        panel._run_action()
        assert _wait_for(lambda: AppState.get().preview_overlay is None), \
            "the completed job did not open its result"

        panel.hide(); _app.processEvents()
        assert not single._number_status.isVisible()
        assert AppState.get().preview_overlay is None
    finally:
        panel.close(); panel.deleteLater()
        vp.deleteLater(); _app.processEvents()


def test_placing_on_a_sheet_uses_the_visible_page():
    """Fit-to-sheet measured the MediaBox and then set the crop to the sheet,
    so the hidden drawing filled the paper. A rotated page was measured
    unturned and the rotation flag turned the sheet a second time."""
    from reportlab.lib.pagesizes import A4 as _A4
    cropped = _cropped("fit_crop")
    out = os.path.join(_TMP, "fit_crop_out.pdf")
    _place_on_sheet(cropped, out, _A4[0], _A4[1], FIT, 100)
    size, img = _render(out)
    assert abs(size[0] - _A4[0]) < 2 and abs(size[1] - _A4[1]) < 2, size
    c = _counts(img)
    assert not _hidden_is_back(c) and c.get("magenta", 0) > 10, c

    turned = _cropped("fit_rot", rotate=90, bar=True)
    shown, _img = _render(turned)
    out = os.path.join(_TMP, "fit_rot_out.pdf")
    _place_on_sheet(turned, out, shown[0], shown[1], FIT, 100)
    size, img = _render(out)
    assert abs(size[0] - shown[0]) < 2 and abs(size[1] - shown[1]) < 2, (
        f"sheet displays as {size}, the page on screen is {shown}")
    assert _dark_side(img) == "left", f"the bar moved to {_dark_side(img)}"
    assert not _hidden_is_back(_counts(img))

    out = os.path.join(_TMP, "scale_crop_out.pdf")
    _scale_pages(cropped, out, 1.0)
    size, img = _render(out)
    vis = displayed_size(PdfReader(cropped).pages[0])
    assert abs(size[0] - vis[0]) < 2 and abs(size[1] - vis[1]) < 2, (
        f"100% became {size}, the visible page is {vis}")
    assert not _hidden_is_back(_counts(img))


def test_a_blank_page_matches_the_cropped_page_it_follows():
    from tools._base import ensure_view_snapshot
    from tools.viewer.tab import PdfTab
    src = _cropped("blank_src")
    tab = PdfTab(src)
    st = AppState.get()
    st.open_pdf(tab.pdf_path)
    st.page_model = tab.model
    tab._build_manage_once()
    tab._manage_panel._insert_blank()
    doc = pdfium.PdfDocument(ensure_view_snapshot(tab.pdf_path))
    try:
        shown = (doc[0].get_width(), doc[0].get_height())
        blank = (doc[1].get_width(), doc[1].get_height())
    finally:
        doc.close()
    tab.deleteLater()
    assert abs(blank[0] - shown[0]) < 2 and abs(blank[1] - shown[1]) < 2, (
        f"blank is {blank}, the page it follows shows as {shown}")


def test_preflight_measures_the_visible_page():
    """The size check used the MediaBox, so a cropped page passed as the old
    sheet."""
    src = _cropped("pre_crop")
    a4 = (A4[0], A4[1])
    checks = {k: False for k in (
        "size", "orient", "colour", "enc", "bleed", "fonts", "dpi", "trans", "layers")}
    checks["size"] = True
    lines, _verdict = _preflight(src, checks, a4, 300, null_progress())
    text = "\n".join(lines)
    assert "595" not in text.split("PROBLEME")[-1] or "240" in text or "310" in text
    assert any("pt !=" in line for line in lines), (
        f"a cropped page was accepted as the full sheet:\n{text}")
    # and an ordinary A4 still passes the same check
    lines, verdict = _preflight(FX["normal"], checks, a4, 300, null_progress())
    assert not any("pt !=" in line for line in lines), (
        f"a plain A4 was rejected:\n" + "\n".join(lines) + "\n" + verdict)


def test_preflight_size_accounts_for_user_unit():
    from unittest.mock import patch

    src = os.path.join(_TMP, "preflight_user_unit.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    c.showPage()
    c.save()
    with pikepdf.open(src, allow_overwriting_input=True) as pdf:
        pdf.pages[0].obj["/UserUnit"] = 2
        pdf.save(src)
    checks = {k: False for k in (
        "size", "orient", "colour", "enc", "bleed", "fonts", "dpi", "trans", "layers")}
    checks["size"] = True
    # Measuring paper size should not require opening the raster renderer.
    with patch("tools.panels.preflight._open_pdf", side_effect=AssertionError("unexpected render")):
        lines, verdict = _preflight(src, checks, A4, 300, null_progress())
    assert any("pt !=" in line for line in lines), (lines, verdict)
    lines, verdict = _preflight(src, checks, tuple(2 * v for v in A4), 300, null_progress())
    assert not any("pt !=" in line for line in lines), (lines, verdict)


def test_preflight_does_not_claim_unchecked_file_is_print_ready():
    checks = {k: False for k in (
        "size", "orient", "colour", "enc", "bleed", "fonts", "dpi", "trans", "layers")}
    lines, verdict = _preflight(FX["normal"], checks, None, 300, null_progress())
    assert "Keine wirksamen Prüfungen ausgewählt." in lines
    assert verdict == "Keine wirksamen Prüfungen ausgewählt."
    checks["size"] = True  # "Any size" has no target to compare against.
    lines, verdict = _preflight(FX["normal"], checks, None, 300, null_progress())
    assert verdict == "Keine wirksamen Prüfungen ausgewählt."
    checks["size"] = False
    checks["enc"] = True
    lines, verdict = _preflight(FX["normal"], checks, None, 300, null_progress())
    assert "Die ausgewählten Prüfungen haben keine Probleme gefunden." in lines
    assert verdict == "BESTANDEN"


def test_exporting_pages_as_images_uses_the_crop():
    """Poppler defaults to the MediaBox, so PDF-to-images and the OCR render
    exported the hidden page."""
    src = _cropped("img_crop")
    out = os.path.join(_TMP, "img_crop.png")
    fmt = next(f for f in export_formats() if f.key == "png")
    export_document(((src, 0, 0),), out, fmt, null_progress(), dpi=72)
    from PIL import Image
    im = Image.open(out)
    vis = displayed_size(PdfReader(src).pages[0])
    assert abs(im.size[0] - vis[0]) < 3 and abs(im.size[1] - vis[1]) < 3, (
        f"exported {im.size}, the visible page is {vis[0]:.0f}x{vis[1]:.0f}")


def test_the_numbered_document_keeps_its_form():
    """Numbering a document must not take its form fields away.

    The pages were written with pypdf's add_page, which copies the page but
    not the catalog's /AcroForm — so the numbered file had no fields at all
    and could no longer be filled in."""
    path = os.path.join(_TMP, "nums_form.pdf")
    c = canvas.Canvas(path, pagesize=A4)
    c.setFont("Helvetica", 12)
    c.drawString(60, 780, "Auftrag")
    c.acroForm.textfield(name="kunde", value="Firma Muster GmbH", x=60,
                         y=700, width=300, height=24, borderWidth=1,
                         fontSize=12)
    c.showPage(); c.save()

    out = _numbers(path, "nums_form_out")
    fields = PdfReader(out, strict=False).get_fields()
    assert fields and "kunde" in fields, "the numbered document lost its form"
    assert fields["kunde"]["/V"] == "Firma Muster GmbH"
