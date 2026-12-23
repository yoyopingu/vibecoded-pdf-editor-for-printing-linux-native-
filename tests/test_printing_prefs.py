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
