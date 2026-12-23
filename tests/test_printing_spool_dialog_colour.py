"""Printing: spool behavior."""
import os
import shutil
from subprocess import CompletedProcess
from unittest.mock import patch
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
import pypdfium2 as pdfium
from tools.jobs import null_progress
from tools.panels._colour import _colour_histogram, _hist_stats
from tests.support import _TMP, _app


def test_print_never_destroys_colour_in_the_spooled_file():
    """Choosing greyscale must ask the *printer* for monochrome, not bake it
    into the job.

    Qt reports defaultColorMode() == GrayScale for driverless/IPP queues that
    are plainly colour (an EPSON ET-8500 and two Xerox presses on this machine),
    so the dialog opened in Graustufen — and greyscale was applied by converting
    the PDF with Ghostscript before spooling. The colour was gone for good: a job
    re-routed to a colour printer, or settings chosen on another machine, could
    not bring it back. Every mode now leaves the file's colour intact and
    expresses the choice as a CUPS option."""
    import subprocess
    from reportlab.lib import colors
    src = os.path.join(_TMP, "print_colour.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    c.setFillColor(colors.HexColor("#d02030")); c.rect(60, 500, 460, 220, fill=1, stroke=0)
    c.setFillColor(colors.HexColor("#1f77d0")); c.rect(60, 250, 460, 220, fill=1, stroke=0)
    c.showPage(); c.save()

    def saturation(path):
        from tools.render.document_cache import PDFIUM_LOCK
        with PDFIUM_LOCK, pdfium.PdfDocument(path) as doc:
            page = doc[0]
            try:
                bitmap = page.render(scale=0.4)
                try:
                    pil = bitmap.to_pil().convert("RGB")
                finally:
                    bitmap.close()
            finally:
                page.close()
        return _hist_stats(_colour_histogram(pil), 20)[0]

    src_sat = saturation(src)
    assert src_sat > 100, "fixture is not colourful enough to test with"

    from tools.viewer.tab import PdfTab
    from tools.printing.dialog import PrintDialog
    from tools.printing.spool import print_via_gs

    tab = PdfTab(src)
    dlg = PrintDialog(tab.pdf_path, tab.model, tab)
    captured = {}
    real = subprocess.run

    def spy(cmd, *args, **kwargs):
        if cmd[0] != "lp":
            return real(cmd, *args, **kwargs)
        captured["opts"] = [cmd[i + 1] for i, value in enumerate(cmd) if value == "-o"]
        shutil.copyfile(cmd[-1], captured["file"])
        return CompletedProcess(cmd, 0, stdout="request id is test-1", stderr="")

    try:
        assert dlg.color_combo.isEnabled()
        assert dlg.color_combo.currentData() == "auto"
        expected = {"auto": [], "color": ["print-color-mode=color"],
                    "mono": ["print-color-mode=monochrome", "ColorModel=Gray"]}
        for mode, want in expected.items():
            captured["file"] = os.path.join(_TMP, f"spooled_{mode}.pdf")
            with patch("subprocess.run", side_effect=spy):
                print_via_gs(dlg.pdf_path, dlg.model, [0], 1, mode, False,
                             False, "long", "test-printer", 0, "A4", 0, null_progress())
            got = [o for o in captured["opts"]
                   if "color" in o.lower() or o.startswith("ColorModel")]
            assert got == want, f"{mode}: sent {got}, expected {want}"
            assert saturation(captured["file"]) == src_sat, mode
    finally:
        dlg.close()
        dlg.deleteLater()
        tab.deleteLater()
        _app.processEvents()
    return "auto / color / mono, colour intact"

