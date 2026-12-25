"""Printing: prefs behavior."""
from tests.support import _app
from tests.printing_support import _print_dialog, _settle_queries, _stub_queue


def test_legacy_paper_override_restores_the_effective_choice():
    import json

    from tools.printing import prefs

    prefs.forget()
    try:
        prefs._settings().setValue(prefs._BY_PRINTER, json.dumps({
            "office": {"paper": "A3", "by_page_size": True},
            "press": {"paper": "SRA3", "by_page_size": False},
        }))
        assert prefs.for_printer("office") == {"paper": ""}
        assert prefs.for_printer("press") == {"paper": "SRA3"}
    finally:
        prefs.forget()


def test_the_dialog_reopens_on_what_was_used_last():
    """It opened on the queue's defaults every time, so the same job printed the
    same way all day meant re-picking the tray, the paper and the sides on every
    document.

    A printer without remembered settings opens one-sided."""
    import tools.printing.dialog as dialog_mod
    from tools.printing import prefs

    queue = ("PageSize/Media Size: *A4 Letter A3\n"
             "InputSlot/Media Source: Auto *Tray1 Tray2\n"
             "Duplex/2-Sided Printing: *None DuplexNoTumble DuplexTumble\n")

    def opened():
        tab, dlg = _print_dialog(3, "prefs_tab.pdf")
        # Let the real printer-list fetch land first: it re-runs
        # _on_printer_changed when it does, which would undo the stand-in queue
        # set up below.
        _settle_queries(dlg)
        dialog_mod._QUEUE_INFO_CACHE.clear()
        dlg.printer_combo.blockSignals(True)
        dlg.printer_combo.clear()
        dlg.printer_combo.addItem("office", "office")
        dlg.printer_combo.blockSignals(False)
        dlg._on_printer_changed()
        _settle_queries(dlg)
        return tab, dlg

    prefs.forget()
    try:
        with _stub_queue(queue):
            tab, dlg = opened()
            # The queue's own paper is no longer copied into the combo: the
            # dialog stays on "leave it to the printer", which is the same
            # sheet without naming it on the job.
            assert dlg.paper_combo.currentData() == "", \
                "the queue's paper was copied into the job as an override"
            assert dlg.duplex_check.isChecked() is False, "fresh printer must open one-sided"

            dlg.paper_combo.setCurrentIndex(dlg.paper_combo.findData("A3"))
            dlg.duplex_check.setChecked(True)
            dlg.source_combo.setCurrentIndex(dlg.source_combo.findData("Tray2"))
            dlg.copies_spin.setValue(5)
            dlg.reverse_check.setChecked(True)
            dlg.poster_pct.setValue(150)
            dlg.nup_count.setCurrentIndex(0)          # 2
            dlg.booklet_bind.setCurrentIndex(1)       # right
            dlg._set_handling("nup")
            prefs.remember("office", dlg._current_settings())
            dlg.deleteLater(); tab.deleteLater(); _app.processEvents()

            tab2, dlg2 = opened()
            assert dlg2.paper_combo.currentData() == "A3", "forgot the paper"
            assert dlg2.duplex_check.isChecked() is True, "forgot the sides"
            assert dlg2.source_combo.currentData() == "Tray2", "forgot the tray"
            assert dlg2.handling == "nup", "forgot the handling tab"
            assert dlg2.nup_count.currentData() == 2, "forgot pages/sheet"
            assert dlg2.poster_pct.value() == 150, "forgot tile scale"
            assert dlg2.booklet_bind.currentData() == "right", "forgot bind"
            assert dlg2.selected_paper() == "A3"

            dlg2._set_orient_idx(2)
            dlg2.paper_combo.setCurrentIndex(
                dlg2.paper_combo.findData(dlg2.PAPER_CUSTOM))
            dlg2.paper_w_mm.setValue(200)
            dlg2.paper_h_mm.setValue(150)
            prefs.remember("office", dlg2._current_settings())
            dlg2._set_orient_idx(1)
            dlg2.paper_w_mm.setValue(320)
            dlg2.paper_h_mm.setValue(450)
            dlg2.paper_combo.setCurrentIndex(dlg2.paper_combo.findData("A3"))
            dlg2._restore_saved("office")
            assert dlg2.paper_combo.currentData() == dlg2.PAPER_CUSTOM
            assert (dlg2.paper_w_mm.value(), dlg2.paper_h_mm.value()) == (200, 150)
            assert dlg2.selected_paper() == "Custom.200x150mm"
            assert dlg2.orient_idx == 2
            assert dlg2.paper_w_mm.isVisibleTo(dlg2)
            assert dlg2.paper_h_mm.isVisibleTo(dlg2)

            assert dlg2.copies_spin.value() == 1, "copies are a job, not a habit"
            assert dlg2.reverse_check.isChecked() is False, "reverse is a job"
            assert prefs.last_printer() == "office"
            prefs.remember("office", {**dlg2._current_settings(), "nup_count": 7})
            dlg2._restore_saved("office")
            assert dlg2.nup_count.currentData() == 4, "invalid nup count must fall back to 4"
            dlg2.deleteLater(); tab2.deleteLater(); _app.processEvents()
    finally:
        prefs.forget()

