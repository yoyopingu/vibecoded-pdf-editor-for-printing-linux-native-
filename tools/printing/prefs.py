"""
What the print dialog remembers between runs.

The dialog opened on the queue's defaults every time, so a shop that prints the
same job the same way all day re-picked the tray, the paper and the sides on
every document. Acrobat and the GTK dialog both reopen on what you used last.

Remembered per printer, not globally: the tray that means "letterhead" on one
machine is not the same drawer on another, and a saved paper size from a
different queue may not even exist on this one. The printer itself is
remembered globally — that is the one the dialog should open on.

On initial open, the dialog restores the last successful job's settings
for the selected printer or starts one-sided. Within the dialog, switching
printers uses the selected queue's system defaults for every printer
setting, duplex included: the job in flight belongs to the printer being
left, so the target starts from the queue's own default — one-sided when
the queue reports none. The duplex choice stored the moment the box is
touched is what the next *open* restores; a switch does not carry it.
"""

import json
import logging

from PyQt6.QtCore import QSettings

# The same store the rest of the app uses.
_ORG, _APP = "CopyShop", "PDFSuite"
_LAST_PRINTER = "printing/last_printer"
_BY_PRINTER = "printing/by_printer"

# Only settings that describe *how* to print. Not the copy count, which is a
# property of the job in front of you rather than of how you like to print, and
# not the page range or reverse order, which belong to the document. Sheet
# from–to on a booklet is the same kind of job bound. The percentage beside
# "Feste Größe" is too: it goes back to 100 % whenever the dialog closes,
# so a one-off 70 % does not quietly shrink the next job.
REMEMBERED = ("paper", "paper_w", "paper_h", "orientation", "color", "scale",
              "collate", "duplex", "duplex_edge", "paper_source",
              "comments_forms", "handling",
              "tile_pct", "overlap_mm", "cut_marks", "labels",
              "nup_count", "nup_order", "nup_border", "nup_rotate",
              "booklet_bind", "booklet_side", "booklet_rotate")


def _settings():
    return QSettings(_ORG, _APP)


def last_printer():
    """The printer the dialog should open on, or None."""
    value = _settings().value(_LAST_PRINTER, "")
    return value or None


def _all():
    try:
        raw = _settings().value(_BY_PRINTER, "")
        store = json.loads(raw) if raw else {}
        return store if isinstance(store, dict) else {}
    except Exception:
        logging.debug("printing prefs: unreadable store", exc_info=True)
        return {}


def for_printer(printer_name):
    """What was last used on this printer, as a dict — empty if nothing."""
    if not printer_name:
        return {}
    saved = _all().get(printer_name)
    if not isinstance(saved, dict):
        return {}
    # The old checkbox overrode the dropdown. Preserve the effective paper
    # so reopening an older job cannot unexpectedly request a specific size.
    saved = dict(saved)
    if saved.pop("by_page_size", False) is True:
        saved["paper"] = ""
    return saved


def remember(printer_name, values, *, make_last=True):
    """Store what the operator prints this printer with.

    A successful job hands over its whole settings; the duplex dialog also
    hands over its choice the moment the box is touched, so a choice made
    but not yet printed is what the next *open* restores — a printer
    *switch* resets the box to that printer's system-defined default."""
    if not printer_name:
        return
    kept = {k: v for k, v in values.items() if k in REMEMBERED}
    try:
        store = _all()
        store[printer_name] = kept
        qs = _settings()
        qs.setValue(_BY_PRINTER, json.dumps(store))
        if make_last:
            qs.setValue(_LAST_PRINTER, printer_name)
        qs.sync()
    except Exception:
        logging.debug("printing prefs: could not save", exc_info=True)


def forget():
    """Drop everything remembered. For tests, and for a settings reset."""
    qs = _settings()
    qs.remove(_BY_PRINTER)
    qs.remove(_LAST_PRINTER)
    qs.sync()
