"""
AppState — Zentraler PDF-Kontext
=================================
Singleton der den aktuellen Zustand der App hält.
Alle Tools holen sich die aktuelle PDF von hier,
statt selbst eine Datei-Dialog zu öffnen.

Verwendung:
    state = AppState.get()
    path  = state.current_pdf      # aktuell geöffnete PDF
    state.open_pdf(path)           # neue PDF öffnen
    state.open_result(path, title) # Ergebnis in neuem Tab öffnen
"""
from PyQt6.QtCore import QObject, QSettings, pyqtSignal
from tools.i18n import tr

# The live palette a tool panel asks for by name, through theme_color(). Filled
# from tools/theme.py — the single source — and updated in place by
# apply_theme_globally when the theme changes. In place, not rebound: panels
# read it through theme_color() at paint time, but the dict is also the thing
# the shell mutates, and a rebind here would leave them on the old one.
from tools.theme import SHELL_KEYS as _SHELL_KEYS, shell_colours as _shell_colours

THEME = {k: _shell_colours("light")[k] for k in _SHELL_KEYS}

def theme_color(key: str) -> str:
    return THEME.get(key, "#000000")


class AppState(QObject):
    # Signals
    pdf_changed         = pyqtSignal(str)          # neue PDF geöffnet
    result_ready        = pyqtSignal(str, str)      # (pfad, tab_titel) — öffne in neuem Tab
    status_message      = pyqtSignal(str)           # Statuszeile aktualisieren
    current_page_changed = pyqtSignal(int)          # aktuell angezeigte Seite gewechselt (0-basiert)
    preview_overlay_changed = pyqtSignal(object)    # tool preview drawn over the current page
    page_boxes_changed = pyqtSignal(bool)
    history_changed     = pyqtSignal()             # what undo/redo can do may have changed

    _instance = None

    def __init__(self):
        super().__init__()
        self._current_pdf  = ""
        self.page_model    = None   # aktuelles PageModel
        self._current_page = 0     # aktuell angezeigte Seite (0-basiert)
        self.preview_overlay = None
        self._preview_overlay_owner = None

    def set_preview_overlay(self, owner, spec):
        self._preview_overlay_owner = owner
        if self.preview_overlay != spec:
            self.preview_overlay = spec
            self.preview_overlay_changed.emit(spec)

    def clear_preview_overlay(self, owner):
        if self._preview_overlay_owner is owner:
            self._preview_overlay_owner = None
            if self.preview_overlay is not None:
                self.preview_overlay = None
                self.preview_overlay_changed.emit(None)

    def show_page_boxes(self):
        return QSettings("CopyShop", "PDFSuite").value(
            "appearance/page_boxes", False, type=bool)

    def set_show_page_boxes(self, enabled):
        if enabled != self.show_page_boxes():
            QSettings("CopyShop", "PDFSuite").setValue("appearance/page_boxes", enabled)
            self.page_boxes_changed.emit(enabled)

    @classmethod
    def get(cls) -> "AppState":
        if cls._instance is None:
            cls._instance = AppState()
        return cls._instance

    @property
    def current_pdf(self) -> str:
        return self._current_pdf

    @current_pdf.setter
    def current_pdf(self, path: str):
        self._current_pdf = path
        self.pdf_changed.emit(path)

    @property
    def current_page(self) -> int:
        return self._current_page

    @current_page.setter
    def current_page(self, idx: int):
        # Emit only on an actual change so panels (e.g. Crop/N-Up previews)
        # can refresh when the page picked in "Seiten verwalten" changes.
        changed = (idx != self._current_page)
        self._current_page = idx
        if changed:
            self.current_page_changed.emit(idx)

    def open_pdf(self, path: str):
        self.current_pdf = path

    def open_result(self, path: str, title: str = ""):
        """Signal an den Viewer: öffne dieses Ergebnis in einem neuen Tab."""
        if not title:
            import os
            title = os.path.basename(path)
        self.result_ready.emit(path, title)
        self.status_message.emit(tr('Ergebnis geöffnet: {p0}').format(p0=title))

    def has_pdf(self) -> bool:
        import os
        return bool(self._current_pdf) and os.path.isfile(self._current_pdf)
