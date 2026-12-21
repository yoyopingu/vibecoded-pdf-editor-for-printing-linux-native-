"""Printing: prefs behavior."""
import os, shutil
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
import pypdfium2 as pdfium
from unittest.mock import patch
from tools.jobs import null_progress
from tools.panels._colour import _colour_histogram, _hist_stats
from tests.support import FX, _TMP, _app, _open, _page_labels, _spin, _wait_for
from tests.printing_support import _print_dialog, _stub_queue, _fake_qt_printer


def test_the_queue_wins_over_qt_on_every_open_not_just_the_first():
    """CUPS is asked in the background and the answer is cached for the session.
    A cached answer is applied on the spot — so when the ask happened at the top
    of _on_printer_changed, everything below it promptly overwrote the answer
    with Qt's, and the dialog came back to Letter and two-sided on the second
    and every later open. The first open looked right, which is what made it
    easy to believe it was fixed.

    Opening on a printer without saved settings starts one-sided. Switching
    printers reloads system defaults for the selected queue — duplex
    included: the target starts from the queue's setting, one-sided when it
    reports none, and the remembered job is restored by an open, not by a
    switch."""
    import tools.printing.dialog as dialog_mod
    from PyQt6.QtPrintSupport import QPrinter
    from PyQt6.QtGui import QPageSize
    from tools.printing import prefs

    queue = ("PageSize/Media Size: *A4 Letter A3\n"
             "Duplex/2-Sided Printing: *None DuplexNoTumble DuplexTumble\n")
    prefs.forget()
    dialog_mod._QUEUE_INFO_CACHE.clear()
    opened = []
    try:
        with _fake_qt_printer(QPageSize.PageSizeId.Letter,
                              QPrinter.DuplexMode.DuplexLongSide), _stub_queue(queue):
            for attempt in range(3):
                tab, dlg = _print_dialog(3, f"qt_vs_cups_{attempt}.pdf")
                opened.append((tab, dlg))
                _spin(60, 0.0)
                dlg.printer_combo.blockSignals(True)
                dlg.printer_combo.clear()
                dlg.printer_combo.addItem("office", "office")
                dlg.printer_combo.addItem("press", "press")
                dlg.printer_combo.addItem("PDF", dialog_mod.PDF_PRINTER)
                dlg.printer_combo.blockSignals(False)
                dlg._on_printer_changed()
                assert not dlg.duplex_check.isChecked(), "Qt briefly enabled two-sided"
                _spin(40, 0.0)
                # What this has always guarded is that Qt's guess does not
                # win. It cannot now: no paper is chosen at all, so nothing
                # is sent and the queue's own A4 stands. Letter appearing
                # here would still be the bug it always was.
                assert dlg.paper_combo.currentData() == "", (
                    f"open {attempt + 1}: a paper was chosen for the operator")
                assert dlg.paper_combo.currentData() != "Letter", (
                    f"open {attempt + 1}: Qt's Letter beat the queue")
                assert dlg.duplex_check.isChecked() is False, (
                    f"open {attempt + 1}: Qt's duplex beat the queue's one-sided")
                prefs.remember("office", {"paper": "A3", "duplex": True})
                dlg.paper_combo.setCurrentIndex(dlg.paper_combo.findData("A3"))
                dlg.duplex_check.setChecked(True)
                dlg.color_combo.setCurrentIndex(dlg.color_combo.findData("mono"))
                dlg.copies_spin.setValue(2)
                queued = []

                def switch(target):
                    with patch("tools.jobs.submit") as submit:
                        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(target))
                    requests = [call.kwargs["on_done"] for call in submit.call_args_list
                                if call.kwargs.get("name") == "queue-info"]
                    assert len(requests) == 1, (target, submit.call_args_list)
                    return requests[0]

                for target in ("press", "office", "press"):
                    queued.append(switch(target))
                # A slow queue must never show an unchecked placeholder.
                assert dlg.duplex_check.isHidden()
                assert dlg.duplex_edge_combo.isHidden()
                assert not dlg._duplex_loading.isHidden()
                dlg._do_print()
                assert dlg.status_lbl.text() == dialog_mod.tr(dialog_mod._LOADING_PRINTER_DEFAULTS)
                duplex_default = {"defaults": {"duplex": True, "duplex_edge": "short"}}
                queued[0](duplex_default)
                assert dlg.duplex_check.isHidden(), "a stale answer ended loading"
                queued[2](duplex_default)
                assert dlg.status_lbl.text() != dialog_mod.tr(dialog_mod._LOADING_PRINTER_DEFAULTS)
                assert dlg._duplex_loading.isHidden()
                assert not dlg.duplex_check.isHidden()
                assert not dlg.duplex_edge_combo.isHidden()
                assert dlg.duplex_check.isChecked()
                assert dlg.duplex_edge_combo.currentData() == "short"

                answer = switch("office")
                answer({"defaults": {"duplex": False},
                        "sources": ("InputSlot", ["Tray1", "Tray2"], "Tray1")})
                assert dlg.paper_combo.currentData() == ""
                assert dlg.color_combo.currentData() == "auto"
                assert dlg.source_combo.currentData() is None
                assert dlg.copies_spin.value() == 2
                # …and the duplex resets too: office is remembered as
                # two-sided, but a switch starts from the system-defined
                # default — the queue's one-sided setting — and the
                # remembered job is restored by an open, not by a switch.
                assert not dlg.duplex_check.isChecked()
                assert not dlg.duplex_edge_combo.isEnabled()

                answer = switch("press")
                dlg.duplex_check.setChecked(True)
                answer({"defaults": {"duplex": False}})
                assert dlg.duplex_check.isChecked(), "a late answer overwrote an operator choice"

                answer = switch("office")
                answer({})  # No defaults were reported.
                assert not dlg.duplex_check.isHidden()
                assert not dlg.duplex_check.isChecked()

                answer = switch("press")
                dlg.printer_combo.setCurrentIndex(
                    dlg.printer_combo.findData(dialog_mod.PDF_PRINTER))
                answer(duplex_default)
                assert dlg._duplex_loading.isHidden()
                assert not dlg.duplex_check.isHidden()
                assert not dlg.duplex_check.isEnabled()
                assert not dlg.duplex_check.isChecked()
                prefs.forget()
    finally:
        prefs.forget()
        for tab, dlg in opened:
            dlg.close()
            dlg.deleteLater(); tab.deleteLater()
        _app.processEvents()


def test_a_switch_back_resets_the_printer_to_its_system_default():
    """A switch is a reset, not a carry-over: the target printer starts from
    its system-defined default — the queue's duplex setting when it reports
    one, one-sided when it has none — because the job in flight belongs to
    the printer being left. The remembered job is restored by an *open*, not
    by a switch, which is why the operator's choice stays in prefs while the
    switch ignores it."""
    import tools.printing.dialog as dialog_mod
    from tools.printing import prefs

    prefs.forget()
    dialog_mod._QUEUE_INFO_CACHE.clear()
    old_list = dialog_mod._PRINTER_LIST_CACHE
    dialog_mod._PRINTER_LIST_CACHE = None
    tab, dlg = _print_dialog(3, "untick_tab.pdf")
    queued = []
    try:
        # The stand-in combo below only survives if the real enumeration has
        # landed first — a late list rebuilds over it. The cleared cache
        # forces the placeholder path, whose arrival is observable.
        assert _wait_for(lambda: dlg.printer_combo.findData("none") < 0,
                         timeout=10), "the printer list never arrived"
        with _stub_queue("Duplex/2-Sided Printing: None *DuplexNoTumble "
                         "DuplexTumble\n"):
            dlg.printer_combo.blockSignals(True)
            dlg.printer_combo.clear()
            dlg.printer_combo.addItem("office", "office")
            dlg.printer_combo.addItem("press", "press")
            dlg.printer_combo.blockSignals(False)

            def switch(target):
                with patch("tools.jobs.submit") as submit:
                    dlg.printer_combo.setCurrentIndex(
                        dlg.printer_combo.findData(target))
                queued.extend(call.kwargs["on_done"]
                              for call in submit.call_args_list
                              if call.kwargs.get("name") == "queue-info")
                return queued[-1]

            dlg._on_printer_changed()          # opens on office, one-sided
            _spin(40, 0.0)
            assert not dlg.duplex_check.isChecked()

            switch("press")                    # a duplex-default queue
            queued[-1]({"defaults": {"duplex": True}})
            assert dlg.duplex_check.isChecked(), \
                "the queue's duplex default did not reach the printer"

            dlg.duplex_check.setChecked(False)  # the operator wants one-sided
            assert not dlg.duplex_check.isChecked()
            assert prefs.for_printer("press").get("duplex") is False, \
                "the choice was not stored when it was made"

            switch("office")                    # away, and back again
            switch("press")
            queued[-1]({"defaults": {"duplex": True}})   # late, duplex-default
            assert dlg.duplex_check.isChecked(), \
                "the switch back did not reset to the system default"
            # The reset is the box, not the memory: the operator's choice is
            # what the next *open* restores.
            assert prefs.for_printer("press").get("duplex") is False
    finally:
        dialog_mod._PRINTER_LIST_CACHE = old_list
        prefs.forget()
        dlg.close()
        dlg.deleteLater(); tab.deleteLater()
        _app.processEvents()
