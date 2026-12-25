"""Printing: prefs behavior."""
from unittest.mock import patch

from tools.printing import dialog, prefs


def test_a_remembered_tray_survives_being_stored_and_read_back():
    """The tray combo carried a (keyword, choice) tuple as its item data, and
    QComboBox.findData compares Python objects by identity — so a tuple rebuilt
    from parsed text never matched the one already in the combo, and the
    remembered tray silently did not come back. Literals hide it: they are
    interned, so a toy example works."""
    from PyQt6.QtWidgets import QComboBox

    parsed = "InputSlot Tray2".split()          # not interned, as from lpoptions
    tuples = QComboBox()
    tuples.addItem("Tray2", (parsed[0], parsed[1]))
    assert tuples.findData(("InputSlot", "Tray2")) == -1, \
        "tuple item data now matches by value — the workaround can be dropped"

    strings = QComboBox()
    strings.addItem("Tray2", parsed[1])
    assert strings.findData("Tray2") == 0, "string item data must match by value"

class _PrinterListHarness:
    """Use the real combo and leave printer capability queries out of this test."""

    def __init__(self):
        from PyQt6.QtWidgets import QComboBox

        self.printer_combo = QComboBox()
        self.changed = 0
        self._settings_touched = False
        self._printing = False
        self._pending_printer_list = None

    _apply_printer_list = dialog.PrintDialog._apply_printer_list
    _on_printers_enumerated = dialog.PrintDialog._on_printers_enumerated

    def _on_printer_changed(self):
        self.changed += 1

    def printers(self):
        return [self.printer_combo.itemData(i) for i in range(self.printer_combo.count())]


def test_printer_list_refresh_keeps_the_selected_target_if_it_survives():
    with patch.object(dialog, "_PRINTER_LIST_CACHE", None), \
            patch.object(dialog.prefs, "last_printer", return_value=""):
        dlg = _PrinterListHarness()
        dlg._apply_printer_list(["Officejet"], "")
        assert dlg.printer_combo.currentData() == "Officejet"
        assert dlg.changed == 1

        dlg._on_printers_enumerated(["Officejet"], "")
        assert dlg.changed == 1, "an unchanged list must not re-apply defaults"

        dlg._on_printers_enumerated(["Officejet", "Laser"], "Officejet")
        assert dlg.printers() == [dialog.PDF_PRINTER, "Officejet", "Laser"]
        assert dlg.printer_combo.currentData() == "Officejet"
        assert dlg.changed == 1

        dlg._on_printers_enumerated(["Laser"], "Laser")
        assert dlg.printer_combo.currentData() == "Laser"
        assert dlg.changed == 2


def test_a_refresh_cannot_redirect_an_edited_or_active_job():
    with patch.object(dialog, "_PRINTER_LIST_CACHE", None), \
            patch.object(dialog.prefs, "last_printer", return_value=""):
        for editing, printing in ((True, False), (False, True)):
            dlg = _PrinterListHarness()
            dlg._apply_printer_list(["office"], "office")
            dlg._settings_touched = editing
            dlg._printing = printing
            dlg._on_printers_enumerated(["other"], "other")
            assert dlg.printer_combo.currentData() == "office"
            assert dlg.changed == 1
            assert dlg._pending_printer_list == (["other"], "other")


def test_a_non_mapping_preference_store_is_replaced():
    settings = prefs._settings()
    previous = settings.value(prefs._BY_PRINTER)
    last = settings.value(prefs._LAST_PRINTER)
    try:
        settings.setValue(prefs._BY_PRINTER, "[]")
        assert prefs.for_printer("office") == {}
        prefs.remember("office", {"duplex": True})
        assert prefs.for_printer("office") == {"duplex": True}
        prefs.remember("press", {"duplex": False}, make_last=False)
        assert prefs.for_printer("press") == {"duplex": False}
        assert prefs.last_printer() == "office"
    finally:
        for key, value in ((prefs._BY_PRINTER, previous), (prefs._LAST_PRINTER, last)):
            if value is None:
                settings.remove(key)
            else:
                settings.setValue(key, value)


def test_remember_filters_job_specific_values_and_migrates_old_paper_choice():
    settings = prefs._settings()
    previous = settings.value(prefs._BY_PRINTER)
    last = settings.value(prefs._LAST_PRINTER)
    try:
        prefs.forget()
        prefs.remember('press', {'paper': 'SRA3', 'duplex': True,
                                 'copies': 9, 'page_range': '1-2'})
        assert prefs.for_printer('press') == {'paper': 'SRA3', 'duplex': True}
        settings.setValue(prefs._BY_PRINTER,
                          '{"press":{"paper":"SRA3","by_page_size":true}}')
        assert prefs.for_printer('press') == {'paper': ''}
    finally:
        for key, value in ((prefs._BY_PRINTER, previous), (prefs._LAST_PRINTER, last)):
            if value is None:
                settings.remove(key)
            else:
                settings.setValue(key, value)


def test_corrupt_saved_settings_do_not_guess_custom_stock_or_break_restore():
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QCheckBox, QComboBox, QSpinBox

    def combo(*items):
        widget = QComboBox()
        for value in items:
            widget.addItem(str(value), value)
        return widget

    def spin(low, high, value):
        widget = QSpinBox()
        widget.setRange(low, high)
        widget.setValue(value)
        return widget

    dlg = SimpleNamespace(
        PAPER_CUSTOM='__custom__',
        paper_combo=combo('', '__custom__'),
        paper_w_mm=spin(10, 2000, 320), paper_h_mm=spin(10, 2000, 450),
        color_combo=combo('auto'), comments_combo=combo('document'),
        _collate_sorted=QCheckBox(), _collate_grouped=QCheckBox(),
        duplex_check=QCheckBox(), duplex_edge_combo=combo('long'),
        _source_keyword='InputSlot', source_combo=combo('', 'Tray1'),
        poster_pct=spin(10, 400, 200), poster_overlap=spin(0, 50, 3),
        poster_cutmarks=QCheckBox(), poster_labels=QCheckBox(),
        nup_count=combo(2, 4, 6), nup_order=combo('h'),
        nup_border=QCheckBox(), nup_rotate=QCheckBox(),
        booklet_bind=combo('left'), booklet_side=combo('both'),
        booklet_rotate=QCheckBox(),
        _sync_custom_paper=lambda: None,
        _set_orient_idx=lambda value: None, _set_scale_index=lambda value: None,
        _set_handling=lambda value: None,
    )
    corrupt = {'paper': '__custom__', 'paper_w': 10**100, 'paper_h': 150,
               'paper_source': 42, 'duplex': True, 'tile_pct': 10**100,
               'overlap_mm': -1, 'nup_count': 10**100, 'color': {'bad': 1}}
    with patch.object(prefs, 'for_printer', return_value=corrupt):
        dialog.PrintDialog._restore_saved(dlg, 'office')
    assert dlg.paper_combo.currentData() == ''
    assert dlg.paper_w_mm.value() == 320
    assert dlg.poster_pct.value() == 200 and dlg.poster_overlap.value() == 3
    assert dlg.source_combo.currentData() == ''
    assert dlg.nup_count.currentData() == 4
    assert dlg.duplex_check.isChecked()


def test_switching_and_saving_keep_the_dialog_honest():
    """One dialog for the small state rules around choosing a target."""
    import os
    from tests.printing_support import _print_dialog, _settle_queries
    from tests.support import _TMP, _app
    from tools.i18n import tr
    from tools.printing import dialog

    tab, dlg = _print_dialog(1, "target_rules.pdf")
    try:
        _settle_queries(dlg)
        with patch.object(dialog, "_QUEUE_INFO_CACHE", {}), \
                patch.object(dialog, "submit") as submit:
            dlg._apply_printer_list(["office", "press"], "office", keep="office")
            dlg.paper_combo.setCurrentIndex(dlg.paper_combo.findData(dlg.PAPER_CUSTOM))
            assert dlg.paper_w_mm.isVisibleTo(dlg)
            dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData("press"))
            assert dlg.selected_paper() == ""
            assert not dlg.paper_w_mm.isVisibleTo(dlg), "a size the job will not use"

            # lpoptions timed out: that is not an answer to remember.
            submit.call_args.kwargs["on_error"](TimeoutError())
            assert "press" not in dialog._QUEUE_INFO_CACHE

            # Both old queues are gone from the refreshed list. Moving between
            # them must not lose the list that names the new one.
            dlg._pending_printer_list = (["new"], "new")
            dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData("office"))
            assert dlg._pending_printer_list is not None
            dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(dialog.PDF_PRINTER))
            assert dlg.printer_combo.findData("new") >= 0

        before = open(tab.pdf_path, "rb").read()
        taken = os.path.join(_TMP, "target_taken")
        open(taken + ".pdf", "w").close()
        ask = dialog.QMessageBox
        with patch("PyQt6.QtWidgets.QFileDialog.getSaveFileName") as picker, \
                patch.object(ask, "question",
                             return_value=ask.StandardButton.No) as question:
            picker.return_value = (tab.pdf_path, "")
            assert dlg._ask_print_pdf_path() is None
            assert dlg.status_lbl.text() == tr(
                "Bitte eine andere Zieldatei als die Quelldatei wählen.")
            assert not question.called
            picker.return_value = (taken, "")
            assert dlg._ask_print_pdf_path() is None and question.called
            picker.return_value = (os.path.join(_TMP, "target_free"), "")
            assert dlg._ask_print_pdf_path() == os.path.join(_TMP, "target_free.pdf")
        assert open(tab.pdf_path, "rb").read() == before
    finally:
        dlg.close(); dlg.deleteLater(); tab.deleteLater(); _app.processEvents()
