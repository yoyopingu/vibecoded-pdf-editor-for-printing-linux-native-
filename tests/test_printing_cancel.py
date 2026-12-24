"""Printing: cancelling a running job."""
import os, threading
from unittest import mock
from PyQt6.QtCore import Qt, QEvent
from PyQt6.QtGui import QKeyEvent
from tests.support import _TMP, _app, _wait_for, FX
from tests.printing_support import _print_dialog
from tools.i18n import tr


def test_cancel_stops_the_job_and_hands_the_dialog_back():
    """A running job used to be inescapable: the popup had no way out and
    the dialog stayed disabled until the job ended on its own. Abbrechen
    cancels the job, closes the popup and re-enables the controls — and a
    result that lands after the cancel is dropped, not shown."""
    from tools.jobs import submit
    tab, dlg = _print_dialog()
    gate = threading.Event()
    try:
        # Stand-in for a long spool: a job blocked until released.
        job = submit(lambda j: gate.wait(30), owner=dlg, name="stall")
        dlg._print_job = job
        dlg._set_printing(True)
        dlg._cancel_print_job()

        assert dlg._print_cancelled
        assert job.cancelled
        assert dlg.status_lbl.text() == tr("Druckauftrag abgebrochen.")
        # The controls are live again, not greyed out behind a closed popup.
        # radio_all, not copies_spin: a PDF target keeps copies disabled by
        # design (see _apply_pdf_target_limits), and which printer the dialog
        # happens to sit on is the environment's business, not this test's.
        assert dlg.radio_all.isEnabled()

        # A late result finds the cancel and goes no further.
        dlg._after_print_close = lambda: None
        dlg._finish(list(range(3)), 1, [])
        assert dlg.status_lbl.text() == tr("Druckauftrag abgebrochen."), \
            "a late finish overwrote the cancelled job's status"
        gate.set()
        assert _wait_for(lambda: job.is_finished, timeout=10)
    finally:
        gate.set()
        dlg.close()
        tab.deleteLater()
        _app.processEvents()


def test_cancelled_print_worker_retains_its_unlocked_source():
    import tempfile
    import pikepdf
    import tools.pdf_access as access
    from tools.printing.dialog import PDF_PRINTER, PrintDialog
    from tools.viewer.tab import PdfTab

    started, release = threading.Event(), threading.Event()
    reads = []
    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        encrypted = os.path.join(root, "encrypted.pdf")
        with pikepdf.new() as pdf:
            pdf.add_blank_page()
            pdf.save(encrypted, encryption=pikepdf.Encryption(user="secret", owner="secret"))
        with mock.patch.object(access, "unlocked_dir", return_value=root):
            path = access.unlock_to_temp(encrypted, "secret")
        tab = PdfTab(path)
        dlg = PrintDialog(path, tab.model, tab)

        def delayed(*_args, **_kwargs):
            started.set()
            if release.wait(5):
                with pikepdf.open(path) as pdf:
                    reads.append(len(pdf.pages))
            return []

        try:
            assert _wait_for(dlg._preview.ready_for_print)
            dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(PDF_PRINTER))
            dlg._ask_print_pdf_path = lambda: os.path.join(root, "output.pdf")
            with mock.patch("tools.printing.spool.build_print_pdf", side_effect=delayed):
                dlg._do_print()
                assert _wait_for(started.is_set)
                job = dlg._print_job
                dlg._cancel_print_job()
                access.discard_unlocked_copy(path)
                assert os.path.exists(path)
                release.set()
                assert _wait_for(lambda: job.is_finished)
            assert reads == [1]
        finally:
            release.set()
            dlg.close()
            dlg.deleteLater()
            tab.deleteLater()
            _app.processEvents()
            access.discard_all_unlocked_copies()


def test_the_popup_cancel_button_stops_the_job():
    """The popup used to be a dead end: window-modal, no close button, and
    the dialog disabled until the job ended on its own. Its Abbrechen button
    now stops the job and hands the dialog back — and the stalled job's late
    outcome is dropped."""
    import tools.printing.spool as spool
    from tools.printing.dialog import PDF_PRINTER
    tab, dlg = _print_dialog()
    gate = threading.Event()
    entered = threading.Event()
    completed, failed = [], []
    dlg._print_finished.disconnect()
    dlg._print_failed.disconnect()
    dlg._print_finished.connect(lambda *args: completed.append(args))
    dlg._print_failed.connect(failed.append)

    def stalled(*a, **k):
        """The spool step, stalled: it says so, then waits for the release.
        The patch has to outlive the click — the worker binds the name when
        it gets there, which may be after this test body is done. A cancelled
        job drops the result either way, so what the patch bound does not
        matter."""
        entered.set()
        return gate.wait(30)

    patcher = mock.patch.object(spool, "build_print_pdf", stalled)
    patcher.start()
    try:
        assert _wait_for(lambda: dlg.printer_combo.findData("none") < 0)
        dlg.printer_combo.setCurrentIndex(
            dlg.printer_combo.findData(PDF_PRINTER))
        out = os.path.join(_TMP, "cancel_target.pdf")
        dlg._ask_print_pdf_path = lambda: out
        dlg._do_print()
        assert dlg._progress is not None, "the job started without a popup"
        assert dlg._progress_cancel.text() == tr("Abbrechen")
        # Cancel while the job is provably inside the spool step, so what
        # the cancel has to swallow is a real in-flight result.
        assert _wait_for(entered.is_set, timeout=10), \
            "the job never reached the spool step"
        dlg._progress_cancel.click()
        assert dlg._print_cancelled
        assert dlg._progress is None, "the popup stayed open after cancelling"
        # The busy state is lifted; the PDF target's own limits stay —
        # _set_printing re-applies them after a job, and a cancelled one is
        # the same as a finished one as far as the PDF target is concerned.
        assert dlg.radio_all.isEnabled()
        assert not dlg.copies_spin.isEnabled()
        assert dlg.status_lbl.text() == tr("Druckauftrag abgebrochen.")
        gate.set()
        _app.processEvents()
        assert not completed and not failed, \
            f"a cancelled job delivered a result: {completed} {failed}"
    finally:
        gate.set()
        patcher.stop()
        dlg.close()
        tab.deleteLater()
        _app.processEvents()


def test_the_popup_escape_cancels_like_the_button():
    """Esc on the popup used to hide it — and the Abbrechen button lives
    inside the popup, so the gesture removed the only way out. Esc now
    cancels, like the button and like Esc on the main dialog."""
    from tools.printing.dialog import _ProgressPopup
    calls = []
    popup = _ProgressPopup(None, lambda: calls.append("cancel"))
    try:
        popup.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress,
                                      Qt.Key.Key_Escape,
                                      Qt.KeyboardModifier.NoModifier))
        assert calls == ["cancel"]
        popup.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress,
                                      Qt.Key.Key_F1,
                                      Qt.KeyboardModifier.NoModifier))
        assert calls == ["cancel"], "a key that is not Esc was swallowed"
    finally:
        popup.deleteLater()


def test_handoff_and_cancellation_are_atomic():
    from tools.jobs import Cancelled
    from tools.printing.dialog import _JobReporter

    class Job:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    job = Job()
    reporter = _JobReporter(job, lambda _msg: None)
    assert reporter.cancel()
    assert job.cancelled
    try:
        reporter.begin_handoff()
    except Cancelled:
        pass
    else:
        raise AssertionError("handoff started after cancellation")

    job = Job()
    reporter = _JobReporter(job, lambda _msg: None)
    reporter.begin_handoff()
    assert reporter.handoff_started
    assert not reporter.cancel()
    assert not job.cancelled


def test_cancel_before_handoff_preserves_destination_and_never_calls_lp():
    from tools.jobs import Cancelled
    from tools.printing import spool
    from tools.viewer.model import PageModel

    class Reporter:
        cancelled = True

        def __call__(self, _message):
            pass

        def check(self):
            raise Cancelled()

    reporter = Reporter()
    dest = os.path.join(_TMP, "cancel_preserves_existing.pdf")
    with open(dest, "wb") as handle:
        handle.write(b"existing output")
    try:
        spool.build_print_pdf(FX["normal"], PageModel(1), [0], dest,
                              report=reporter)
    except Cancelled:
        pass
    else:
        raise AssertionError("PDF publication ignored cancellation")
    with open(dest, "rb") as handle:
        assert handle.read() == b"existing output"

    with mock.patch.object(spool, "_run_capturing") as run:
        try:
            spool.print_via_gs(FX["normal"], PageModel(1), [0], 1, "auto", True,
                               False, "long", "queue", spool.FIT, "A4", 0,
                               reporter)
        except Cancelled:
            pass
        else:
            raise AssertionError("lp path ignored cancellation")
        run.assert_not_called()


def test_unconfirmed_lp_handoff_never_retries_through_qt():
    import shutil
    import tools.printing.dialog as dialog_mod
    from tools.printing.dialog import _JobReporter

    tab, dlg = _print_dialog(1, "ambiguous_handoff.pdf")
    failed = []
    finished = []
    try:
        dlg.printer_combo.blockSignals(True)
        dlg.printer_combo.clear()
        dlg.printer_combo.addItem("office", "office")
        dlg.printer_combo.blockSignals(False)
        dlg._use_system_printer_defaults = False
        dlg._queue_request = None
        paper = dlg.paper_combo.findData("A4")
        if paper < 0:
            dlg.paper_combo.addItem("A4", "A4")
            paper = dlg.paper_combo.findData("A4")
        dlg.paper_combo.setCurrentIndex(paper)
        assert _wait_for(lambda: dlg._preview.ready_for_print())
        dlg._print_failed.connect(failed.append)
        dlg._print_finished.connect(lambda *args: finished.append(args))

        def lose_response(*args, **kwargs):
            reporter = next(arg for arg in args if isinstance(arg, _JobReporter))
            reporter.begin_handoff()
            raise RuntimeError("response lost")

        with mock.patch.object(dialog_mod, "print_via_gs", side_effect=lose_response), \
                mock.patch.object(dialog_mod, "prerender_for_qt") as fallback, \
                mock.patch.object(shutil, "which", return_value="/usr/bin/lp"):
            dlg._do_print()
            assert _wait_for(lambda: bool(failed), timeout=20)
            fallback.assert_not_called()
        assert not finished
        assert "Druckerwarteschlange" in failed[0], failed[0]
    finally:
        dlg.close(); dlg.deleteLater(); tab.deleteLater(); _app.processEvents()

def test_queued_events_from_cancelled_job_cannot_reach_a_retry():
    from tools.printing import dialog

    tab, dlg = _print_dialog(1, "cancel_retry.pdf")
    try:
        index = dlg.printer_combo.findData(dialog.PDF_PRINTER)
        dlg.printer_combo.setCurrentIndex(index)
        assert _wait_for(dlg._preview.ready_for_print)
        dlg._ask_print_pdf_path = lambda: os.path.join(_TMP, "cancel_retry_out.pdf")
        with mock.patch.object(dialog, "submit") as submit:
            dlg._do_print()
            stale = submit.call_args.kwargs["on_data"]
            dlg._cancel_print_job()
            dlg._do_print()
            current = submit.call_args.kwargs["on_data"]
            current(("status", ("new job",)))
            stale(("status", ("old job",)))
            stale(("failed", ("old failure",)))
            assert dlg.status_lbl.text() == "new job"
            assert dlg._printing
            assert dlg._progress is not None
            dlg._cancel_print_job()
    finally:
        dlg.close()
        dlg.deleteLater()
        tab.deleteLater()
        _app.processEvents()
