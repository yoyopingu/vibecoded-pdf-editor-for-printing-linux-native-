"""Printing: spool behavior."""
import os
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from tests.support import FX, _TMP
from tests.printing_support import _lp_options, _stub_queue


def test_print_temp_allocation_failure_cleans_first_file():
    import tempfile
    from unittest.mock import patch
    from tools.printing import spool

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        original_mkstemp = tempfile.mkstemp
        for operation in (
            lambda: spool.build_print_pdf('input.pdf', None, [0], 'output.pdf'),
            lambda: spool.print_via_gs('input.pdf', None, [0], 1, 'auto', False,
                                       False, 'long', 'printer', spool.FIT,
                                       '', 0, lambda *_: None),
        ):
            created = []

            def failing_mkstemp(*args, **kwargs):
                if created:
                    raise OSError('temporary storage full')
                kwargs['dir'] = root
                result = original_mkstemp(*args, **kwargs)
                created.append(result[1])
                return result

            with patch('tempfile.mkstemp', side_effect=failing_mkstemp):
                try:
                    operation()
                except OSError:
                    pass
                else:
                    raise AssertionError('allocation failure was ignored')
            assert created and not os.path.exists(created[0])


def test_print_subset_rejects_conflicting_form_values_before_writing():
    import tempfile
    from tools.printing.spool import write_subset_pdf

    class Model:
        order = [0, 1]
        def __init__(self, sources): self.sources = sources
        def page_source(self, uid, _path): return self.sources[uid], 0
        def get_rotation(self, _uid): return 0

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        sources = []
        for i, value in enumerate(('ALPHA', 'OMEGA')):
            path = os.path.join(root, '%s.pdf' % i)
            document = canvas.Canvas(path, pagesize=A4)
            document.acroForm.textfield(name='customer', value=value,
                                        x=60, y=700, width=200, height=25)
            document.showPage()
            document.save()
            sources.append(path)
        destination = os.path.join(root, 'subset.pdf')
        with open(destination, 'wb') as stream:
            stream.write(b'existing')
        try:
            write_subset_pdf(sources[0], Model(sources), [0, 1], destination)
        except ValueError as exc:
            assert 'customer' in str(exc)
        else:
            raise AssertionError('ambiguous print fields were accepted')
        with open(destination, 'rb') as stream:
            assert stream.read() == b'existing'


def test_cancelled_print_subset_closes_writer():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.jobs import Cancelled
    from tools.printing.spool import write_subset_pdf
    from tools.viewer.model import PageModel

    class Stopped:
        def check(self): raise Cancelled()

    original_close = PdfWriter.close
    closed = []
    def close(writer):
        closed.append(writer)
        original_close(writer)
    with patch.object(PdfWriter, 'close', close):
        try:
            write_subset_pdf(FX['single'], PageModel(1), [0],
                             os.path.join(_TMP, 'cancelled_subset.pdf'), progress=Stopped())
        except Cancelled:
            pass
        else:
            raise AssertionError('cancelled subset continued')
    assert len(closed) == 1


def test_unticking_two_sided_says_one_sided():
    """Saying nothing is not the same as saying no.

    With the box unticked the job carried no sides option at all, so the
    queue's own default decided — and a queue defaulted to duplex, which is the
    usual office setting, printed both sides anyway. Unticking the box did
    nothing at all.

    Both spellings, as when it is on: the IPP attribute for driverless queues
    and the PPD keyword for driver ones. GTK's print dialog and Qt's CUPS
    plugin both send one-sided explicitly."""
    off = _lp_options(duplex=False)
    assert "sides=one-sided" in off, off
    assert "Duplex=None" in off, off

    long_edge = _lp_options(duplex=True, edge="long")
    assert "sides=two-sided-long-edge" in long_edge, long_edge
    assert "Duplex=DuplexNoTumble" in long_edge, long_edge

    short_edge = _lp_options(duplex=True, edge="short")
    assert "sides=two-sided-short-edge" in short_edge, short_edge
    assert "Duplex=DuplexTumble" in short_edge, short_edge


def _scaling_sent(**kw):
    """Just the options that decide whether the printer may resize the page."""
    return [o for o in _lp_options(duplex=False, **kw)
            if "scaling" in o or "fit" in o]


def test_fit_to_page_actually_asks_for_a_fit():
    """The bug this test exists for: "An Seite anpassen" did nothing.

    The job carried `fit-to-page` and, from an unrelated branch further down,
    `print-scaling=none` as well. CUPS settles that pair by not scaling —
    measured against pdftopdf, an A6 page on A4 media came back at 1.000
    instead of the 1.835 the fit called for — so the page printed at its own
    size and the option looked broken because it was.

    Nothing that cancels a fit may be sent alongside one.
    """
    sent = _scaling_sent(scale_idx=0)
    assert "print-scaling=none" not in sent, \
        f"the fit is cancelled by a no-scaling option: {sent}"
    assert any(o in sent for o in ("print-scaling=fit", "fit-to-page")), sent
    return f"fit asks for a fit: {sent}"


def test_shrink_never_asks_for_something_that_enlarges():
    """"Auf bedruckbaren Bereich verkleinern" promises it never enlarges.

    `fit-to-page` scales up as readily as down (measured: an A6 page came back
    at 1.835), so it is the wrong request for this mode however convenient it
    looks. `print-scaling=auto-fit` is the one that shrinks an oversized page
    and leaves a small one alone (measured: A3 -> 0.647, A6 -> 1.000).
    """
    sent = _scaling_sent(scale_idx=2)
    assert "fit-to-page" not in sent, f"shrink asked for an enlarging fit: {sent}"
    assert "print-scaling=auto-fit" in sent, sent
    return f"shrink asks only for a shrink: {sent}"


def test_a_fixed_size_forbids_the_printer_from_rescaling():
    """Feste Groesse means the size in the box, at every percentage.

    At anything but 100 % the content is scaled here and centred on the sheet,
    and the job used to carry no scaling option at all after that — leaving
    CUPS's own default (print-scaling=auto) to decide whether to size it
    again. Saying none is what makes the percentage mean what it says.
    """
    for pct in (100, 70, 150):
        sent = _scaling_sent(scale_idx=1, scale_pct=pct)
        assert sent == ["print-scaling=none"], f"{pct}%: {sent}"
    return "100 %, 70 % and 150 % all say print-scaling=none"


def test_every_scaling_mode_sends_exactly_one_instruction():
    """Structural, because the bug was two instructions that disagreed.

    Whatever the mode, and whether or not Ghostscript is installed, the job
    must carry one coherent answer to "may the printer resize this" — and the
    same answer either way, since Ghostscript's absence changes who does the
    work, not what the user asked for.
    """
    from tools.printing import spool
    real = spool.ghostscript_binary
    seen = {}
    try:
        for gs, tag in ((real, "gs"), (lambda: None, "no gs")):
            spool.ghostscript_binary = gs
            for idx in (0, 1, 2):
                sent = _scaling_sent(scale_idx=idx)
                assert sent, f"{tag}, mode {idx}: no scaling instruction at all"
                assert not ("print-scaling=none" in sent and len(sent) > 1), \
                    f"{tag}, mode {idx}: contradictory pair {sent}"
                assert len(sent) == len(set(sent)), f"{tag}, mode {idx}: {sent}"
                seen.setdefault(idx, sent)
                assert seen[idx] == sent, \
                    f"mode {idx} differs with and without Ghostscript: {seen[idx]} vs {sent}"
    finally:
        spool.ghostscript_binary = real
    return "one instruction per mode, the same with or without Ghostscript"


def test_orientation_options_match_the_prepared_physical_page_axes():
    """Automatic turns landscape content into the stock's axes inside the PDF.

    Explicit orientation also uses canonical feed axes, with rotation in the
    content. A queue can turn a prepared page again if sent an orientation
    request, so matching media and prepared pages need no such request.
    """
    import os
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    land = os.path.join(_TMP, "print_landscape.pdf")
    if not os.path.exists(land):
        c = canvas.Canvas(land, pagesize=(A4[1], A4[0]))
        c.drawString(40, 100, "LANDSCAPE"); c.showPage(); c.save()

    def orient_for(src, orient_idx, paper_key="A4"):
        opts = _lp_options(duplex=False, src=src, orient_idx=orient_idx,
                           paper_key=paper_key)
        return [o for o in opts if o.startswith("orientation-requested")]

    for orientation in (0, 1, 2):
        assert orient_for(land, orientation) == []
        assert orient_for(land, orientation, paper_key="Custom.420x297mm") == []
    assert orient_for(FX["normal"], 0) == []
    return "all prepared orientations use matching media and feed axes"


def test_the_chosen_paper_tray_reaches_lp():
    """Under the keyword the queue itself uses — InputSlot on a driver queue,
    media-source on a driverless one — and nothing at all when the user leaves
    it on the printer's default."""
    assert "InputSlot=Tray2" in _lp_options(duplex=False,
                                            paper_source=("InputSlot", "Tray2"))
    assert "media-source=tray-2" in _lp_options(
        duplex=False, paper_source=("media-source", "tray-2"))
    default = _lp_options(duplex=False, paper_source=None)
    assert not [o for o in default if "InputSlot" in o or "media-source" in o], default


def test_paper_sources_are_read_from_the_queue():
    """Parsed from `lpoptions -p NAME -l`, which is what CUPS documents as the
    way to ask. Both kinds of queue answer, in their own vocabulary."""
    import tools.printing.spool as spool

    def with_output(text):
        with _stub_queue(text):
            return spool.printer_options("q"), spool.paper_sources("q")

    opts, source = with_output(
        "PageSize/Media Size: *A4 Letter\n"
        "InputSlot/Media Source: Auto *Tray1 Tray2 Manual\n"
        "Duplex/2-Sided Printing: *None DuplexNoTumble DuplexTumble\n")
    assert source == ("InputSlot", ["Auto", "Tray1", "Tray2", "Manual"], "Tray1"), source
    assert "Duplex" in opts and opts["PageSize"][2] == "A4"

    _opts, source = with_output(
        "media-source/Media Source: *auto tray-1 tray-2\n")
    assert source == ("media-source", ["auto", "tray-1", "tray-2"], "auto"), source

    # A queue with one tray is not worth asking about.
    _opts, source = with_output("InputSlot/Media Source: *Auto\n")
    assert source is None, source




def test_queue_defaults_come_from_cups_not_qt():
    """The dialog opened on Letter and on two-sided for a queue set to A4 and
    one-sided in the desktop's printer settings.

    Both defaults were read from QPrinterInfo, and on a CUPS queue that is not
    reliable — the note on the duplex control already recorded
    defaultDuplexMode() reporting DuplexNone for printers that plainly duplex.
    The starred choice in `lpoptions -l` is the fallback when the queue
    does not provide an IPP default.

    The queue's paper size stays out of it: applying the queue's default named
    a size on the job — the SRA3 bug — so queue_defaults does not answer for
    paper at all, whatever the queue says about it."""
    from tools.printing.spool import queue_defaults

    with _stub_queue("PageSize/Media Size: *A4 Letter Legal\n"
                     "Duplex/2-Sided Printing: *None DuplexNoTumble DuplexTumble\n"):
        assert queue_defaults("q") == {"duplex": False, "duplex_edge": "long"}

    with _stub_queue("PageSize/Media Size: A4 *Letter\n"
                     "Duplex/2-Sided Printing: None DuplexNoTumble *DuplexTumble\n"):
        assert queue_defaults("q") == {"duplex": True, "duplex_edge": "short"}

    # A driverless queue says the same things in PWG/IPP vocabulary.
    with _stub_queue("media/Media Size: *iso_a4_210x297mm na_letter_8.5x11in\n"
                     "sides/2-Sided Printing: *one-sided two-sided-long-edge\n"):
        assert queue_defaults("q") == {"duplex": False, "duplex_edge": "long"}
    with _stub_queue("Duplex/2-Sided Printing: *Off DuplexNoTumble\n"):
        assert queue_defaults("q") == {"duplex": False, "duplex_edge": "long"}
    with _stub_queue("Duplex/2-Sided Printing: *Unknown DuplexNoTumble\n"):
        assert queue_defaults("q") == {}
    with _stub_queue("Duplex/2-Sided Printing: None *DuplexTumble\n"
                     "sides/2-Sided Printing: *one-sided two-sided-long-edge\n"):
        assert queue_defaults("q") == {"duplex": False, "duplex_edge": "long"}

    # A queue that only talks about paper size answers with nothing, rather
    # than a size the dialog would have to carry onto the job.
    with _stub_queue("PageSize/Media Size: *A4.Borderless A4\n"):
        assert queue_defaults("q") == {}
    with _stub_queue("ColorModel/Color Mode: *RGB Gray\n"):
        assert queue_defaults("q") == {"color_mode": "color"}


def test_ipp_sides_default_wins_over_the_driver_default():
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    from tools.printing.spool import queue_defaults

    simplex = "        sides-default (keyword) = one-sided\n"
    long_edge = "        sides-default (keyword) = two-sided-long-edge\n"
    short_edge = "        sides-default (keyword) = two-sided-short-edge\n"
    success = "        status-code = successful-ok (successful-ok)\n"
    duplicate = '        Duplicate "sides-default" attribute in printer-attributes-tag group\n'

    def run(cmd, **kwargs):
        if cmd[0] == "ipptool":
            assert "requested-attributes sides-default" in Path(cmd[-1]).read_text()
            assert cmd[-2] == "ipp://localhost/printers/Copy_1"
            return SimpleNamespace(stdout=reply, returncode=rc)
        assert cmd == ["lpoptions", "-p", "Copy_1", "-l"]
        return SimpleNamespace(stdout="Duplex/2 Sided Printing: None *DuplexNoTumble DuplexTumble\n",
                               returncode=0)

    with patch("shutil.which", return_value="/usr/bin/ipptool"), patch("subprocess.run", run):
        for reply, rc, expected in (
            (success + simplex, 0, (False, "long")),
            (success + simplex + long_edge + duplicate, 1, (False, "long")),
            (success + long_edge + simplex + duplicate, 1, (False, "long")),
            (success + short_edge, 0, (True, "short")),
            (success, 0, (True, "long")),
            ("        status-code = client-error-not-found\n" + simplex, 1, (True, "long")),
        ):
            assert queue_defaults("Copy_1") == dict(zip(("duplex", "duplex_edge"), expected))


def test_bitmap_color_default_reads_the_cups_queue():
    """A Qt grayscale guess must not win over a CUPS colour default; a real
    monochrome default must still be respected by bitmap printing."""
    from tools.printing.spool import queue_defaults

    with _stub_queue("print-color-mode/Color Mode: monochrome *color\n"):
        assert queue_defaults("q")["color_mode"] == "color"
    with _stub_queue("print-color-mode/Color Mode: *monochrome color\n"):
        assert queue_defaults("q")["color_mode"] == "mono"
    with _stub_queue("ColorModel/Color Mode: *Gray RGB CMYK\n"):
        assert queue_defaults("q")["color_mode"] == "mono"


def test_grayscale_pdf_failure_preserves_existing_output():
    from pathlib import Path
    from subprocess import CompletedProcess
    from unittest.mock import patch
    from tools.printing import spool
    from tools.viewer.model import PageModel

    dest = Path(_TMP, "existing_print.pdf")
    dest.write_bytes(b"existing output")
    for binary in (None, "/usr/bin/gs"):
        with patch.object(spool, "ghostscript_binary", return_value=binary), \
                patch.object(spool, "_normalize_pdf", return_value=CompletedProcess(
                    ["gs"], 1, stderr="rewrite failed")):
            try:
                spool.build_print_pdf(FX["normal"], PageModel(5), [0], dest,
                                      color_mode="mono")
            except RuntimeError as exc:
                assert "Ghostscript" in str(exc)
            else:
                raise AssertionError("grayscale output silently fell back to color")
        assert dest.read_bytes() == b"existing output"
