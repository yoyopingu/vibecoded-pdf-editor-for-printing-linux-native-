"""
The tab host — the widget the main window puts on screen.

Opening files, closing tabs and everything that has to happen when one closes:
the render work it started is cancelled, its thumbnails and page renders are
dropped, and the parsed document behind them is released. A loaded page of a
large PDF is hundreds of megabytes, so a tab that is gone must not keep one.
"""
import os, shutil, atexit, logging
from contextlib import closing
from PyQt6 import sip
from PyQt6.QtWidgets import QInputDialog, QProgressDialog, QMessageBox, QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QFileDialog, QApplication, QLineEdit, QSizePolicy, QAbstractSpinBox
from PyQt6.QtCore import Qt, pyqtSignal, QObject, QEvent, QTimer
from PyQt6.QtGui import QKeySequence, QShortcut
from tools.app_state import AppState
from tools.i18n import tr
from tools.export import export_formats, resolve_export, output_paths, export_document
from tools.jobs import Cancelled, Progress, submit
from tools.pdf_access import lease_unlocked_copies, release_unlocked_copies
from tools.render.caches import _FullPageCache, _ThumbnailCache, _set_active
from tools.render.document_cache import release
from tools.viewer.document_tabs import DocumentTabs
from tools.viewer.merge import FileCard, FileGrid, MergeOrderWidget
from tools.viewer.navigation import NavigationButton
from tools.viewer.page_grid import PageCard, PageGrid
from tools.viewer.tab import PdfTab


class _ViewerKeyFilter(QObject):
    """
    Globaler QApplication-Event-Filter.
    Ctrl+Shift+O → Viewer einblenden + Einzelansicht ↔ Seiten verwalten
    Escape       → Viewer einblenden + immer zur Einzelansicht
    Tab wird NICHT abgefangen → Standard-Fokus-Traversal der Widgets.
    """
    def __init__(self, viewer_panel):
        super().__init__(viewer_panel)
        self._vp = viewer_panel

    def eventFilter(self, obj, event):
        # Stand down entirely while a modal dialog (print dialog, settings, file
        # picker, message box) is open, so its own widgets get Tab/Escape/zoom
        # keys for normal focus traversal instead of us hijacking them for the
        # background viewer.
        if QApplication.activeModalWidget() is not None:
            return False
        t = event.type()
        # ShortcutOverride: Qt fragt Widget ob es die Taste übernehmen will.
        # event.accept() tells Qt "send this as KeyPress, not as shortcut".
        # We MUST return False here so Qt still sees the accepted state and
        # dispatches the subsequent KeyPress — returning True would eat the
        # ShortcutOverride entirely and no KeyPress would follow.
        if t == QEvent.Type.ShortcutOverride:
            k = event.key()
            mods = event.modifiers()
            ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
            # Escape is claimed (exits the manage view). Tab is intentionally
            # NOT claimed anymore so it performs normal focus traversal between
            # input fields — the manage view moved to Ctrl+Shift+O.
            if k == Qt.Key.Key_Escape:
                focused = QApplication.focusWidget()
                if not isinstance(focused, QLineEdit):
                    event.accept()
                    return False
            # Qt reports Ctrl+Shift+Tab as Key_Backtab with Ctrl modifier
            zoom_key = k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal,
                             Qt.Key.Key_Minus, Qt.Key.Key_0, Qt.Key.Key_1)
            preview_visible = (self._vp.tabs.pages.isVisible()
                               or self._vp.active_tool_preview is not None)
            if ctrl and (k in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab, Qt.Key.Key_W)
                         or (zoom_key and preview_visible)):
                event.accept()
                return False
            return False

        if t != QEvent.Type.KeyPress:
            return False

        k    = event.key()
        mods = event.modifiers()
        ctrl  = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)

        # Ctrl+Shift+O → toggle the pages overview (Manage view). Handled BEFORE
        # the text-field guard so it works globally, even while a field is
        # focused. This replaces the old plain-Tab binding, which hijacked Tab
        # everywhere and made normal field-to-field focus traversal impossible.
        if ctrl and shift and k == Qt.Key.Key_O:
            try:
                self._vp._toggle_manage()
            except Exception as exc:
                logging.error(f"_toggle_manage: {exc}", exc_info=True)
            return True

        # Nie abfangen wenn ein Textfeld fokussiert ist
        focused = QApplication.focusWidget()
        if isinstance(focused, QLineEdit):
            return False

        # Layout has the guides to undo and no key handler of its own. A number
        # field keeps Ctrl+Z for what is being typed in it.
        if (ctrl and k in (Qt.Key.Key_Z, Qt.Key.Key_Y)
                and self._vp.active_tool_preview is not None
                and not isinstance(focused, QAbstractSpinBox)):
            self._vp.history(redo=k == Qt.Key.Key_Y or shift)
            return True

        if ctrl and k == Qt.Key.Key_R:
            pane = self._vp.active_tool_preview
            if pane is not None and not pane.navigation.rulers.isHidden():
                pane.navigation.rulers.toggle()
                return True

        # Ctrl+W → close current tab (like browser / Acrobat)
        if ctrl and k == Qt.Key.Key_W:
            try:
                idx = self._vp.tabs.currentIndex()
                if idx >= 0:
                    self._vp._close_tab(idx)
            except Exception as exc:
                logging.error(f"_close_tab: {exc}", exc_info=True)
            return True

        # Ctrl+Tab → forward, Ctrl+Shift+Tab (reported as Ctrl+Backtab) → backward
        if ctrl and k == Qt.Key.Key_Tab:
            try:
                self._vp._cycle_tab(forward=True)
            except Exception as exc:
                logging.error(f"_cycle_tab: {exc}", exc_info=True)
            return True
        if ctrl and k == Qt.Key.Key_Backtab:
            try:
                self._vp._cycle_tab(forward=False)
            except Exception as exc:
                logging.error(f"_cycle_tab: {exc}", exc_info=True)
            return True

        # ── Zoom shortcuts — work regardless of which widget has focus ──────
        # Ctrl+0=fit/reset, Ctrl+1=actual size, Ctrl++/= zoom in, Ctrl+- zoom out
        if ctrl and k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal,
                          Qt.Key.Key_Minus, Qt.Key.Key_0, Qt.Key.Key_1):
            # The viewer remains alive behind N-Up and Crop/Scale. Sending its
            # zoom keys there changed an invisible page while the output sheet
            # stayed still. The stage tells us which preview is actually shown.
            pane = self._vp.active_tool_preview
            if pane is not None:
                if k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
                    pane._set_zoom(pane.zoom * 1.25)
                elif k == Qt.Key.Key_Minus:
                    pane._set_zoom(pane.zoom / 1.25)
                elif k == Qt.Key.Key_0:
                    pane.zoom_fit()
                elif k == Qt.Key.Key_1:
                    pane.zoom_actual_size()
                return True
            if not self._vp.tabs.pages.isVisible():
                return False
            tab = self._vp._current()
            if tab:
                in_manage = (tab._stack.currentWidget() is not tab.single)
                if in_manage and tab._manage_panel:
                    # Zoom the thumbnail grid
                    grid = tab._manage_panel.grid
                    try:
                        if k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal): grid.zoom_in()
                        elif k == Qt.Key.Key_Minus:                   grid.zoom_out()
                        elif k == Qt.Key.Key_0:                       grid.zoom_reset()
                    except Exception as exc:
                        logging.error(f"manage zoom shortcut: {exc}", exc_info=True)
                else:
                    sv = tab.single
                    try:
                        if k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal): sv._zoom_in()
                        elif k == Qt.Key.Key_Minus:                   sv._zoom_out()
                        elif k == Qt.Key.Key_0:                       sv._zoom_fit()
                        elif k == Qt.Key.Key_1:                       sv._zoom_actual_size()
                    except Exception as exc:
                        logging.error(f"zoom shortcut: {exc}", exc_info=True)
            return True

        if k == Qt.Key.Key_Escape:
            tab = self._vp._current()
            if tab is not None and tab.single.escape_text_edit():
                return True
            if tab is not None and tab.single._crop_btn.isChecked():
                tab.single._cancel_quick_crop()
                return True
            try:
                self._vp._ensure_single_view()
            except Exception as exc:
                logging.error(f"_ensure_single_view: {exc}", exc_info=True)
            return True
        return False


class PageViewerPanel(QWidget):
    tab_opened = pyqtSignal()  # neuer Tab geöffnet
    tabs_changed = pyqtSignal()  # Tab hinzugefügt/entfernt
    layout_requested = pyqtSignal()
    open_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # Callbacks die MainWindow setzt:
        self.switch_to_viewer   = None   # lambda: main._switch(0)
        self.get_main_stack_idx = None   # lambda: main._nav_index
        self.restore_main_idx   = None   # lambda idx: main._switch(idx)
        self.hide_sidebar       = None   # lambda: sidebar.setVisible(False)
        self.show_sidebar       = None   # lambda: sidebar.setVisible(True)
        self.active_tool_preview = None  # MainWindow's visible output-sheet pane
        self._pre_manage_idx    = None   # gespeicherter Stack-Index vor Manage-Modus
        self._setup_ui()
        AppState.get().result_ready.connect(self._open_tool_result)
        # Qt removes the filter when its parent destroys it. Calling back
        # into the viewer from its destroyed signal can hit a dead wrapper.
        self._key_filter = _ViewerKeyFilter(self)
        QApplication.instance().installEventFilter(self._key_filter)

    def _toggle_manage(self):
        """
        Tab: Einzelansicht ↔ Seiten verwalten umschalten.
        Beim Hineingehen: aktuellen Stack-Index merken.
        Beim Herausgehen: zum gespeicherten Stack-Index zurückkehren.
        """
        if self._toggle_in_progress:
            return   # block re-entrant calls from rapid key presses
        self._toggle_in_progress = True
        try:
            self._toggle_manage_impl()
        finally:
            self._toggle_in_progress = False

    def _toggle_manage_impl(self):
        tab = self._current()
        if tab is not None and tab.single.has_unapplied_text():
            return
        # Wenn wir noch nicht im Viewer sind, müssen wir erst prüfen ob wir
        # gerade schon im Manage-Modus sind (Stack-Index 0 aber Manage aktiv)
        currently_in_manage = (tab is not None and
                               tab._stack.currentWidget() is not tab.single)

        if currently_in_manage:
            # → Manage verlassen und zurück zur vorherigen Ansicht
            tab._exit_manage()
            if self._pre_manage_idx is not None and self.restore_main_idx:
                self.restore_main_idx(self._pre_manage_idx)
            self._pre_manage_idx = None
        else:
            # → Manage betreten: aktuellen Stack-Index speichern, Viewer zeigen
            if self.get_main_stack_idx:
                self._pre_manage_idx = self.get_main_stack_idx()
            if self.switch_to_viewer:
                self.switch_to_viewer()
            tab = self._current()   # nach switch_to_viewer neu holen
            if tab:
                if self.hide_sidebar:
                    self.hide_sidebar()
                show_sb = self.show_sidebar
                def _on_exit():
                    self._manage_tab = None
                    self._sync_workspace_buttons()
                    if show_sb:
                        show_sb()
                try:
                    self._manage_tab = tab
                    tab._enter_manage(on_exit=_on_exit)
                except Exception:
                    import traceback
                    logging.error(traceback.format_exc())
                    if tab.in_manage_mode():
                        tab._exit_manage()
                    self._manage_tab = None
                    if show_sb:
                        show_sb()  # always restore sidebar on failure
        self._sync_workspace_buttons()

    def _ensure_single_view(self):
        """Esc: immer zur Einzelansicht — Manage verlassen, Viewer zeigen, kein Zurück-Sprung."""
        self._leave_manage()
        if self.switch_to_viewer:
            self.switch_to_viewer()

    def _leave_manage(self):
        tab = self._current()
        if tab and tab._stack.currentWidget() is not tab.single:
            tab._exit_manage()
            if self.show_sidebar:
                self.show_sidebar()
        self._pre_manage_idx = None   # Esc bricht den Rücksprung-Pfad ab
        self._sync_workspace_buttons()

    def _sync_workspace_buttons(self):
        self._history_timer.start()
        managing = self._manage_tab is not None
        self._manage_btn.setChecked(managing)
        self._preview_btn.setChecked(not managing and not self._layout_btn.isChecked())

    def set_layout_active(self, active):
        self._layout_btn.setChecked(active)
        self._sync_workspace_buttons()

    def _cycle_tab(self, forward=True):
        """Ctrl+Tab / Ctrl+Shift+Tab: zum nächsten / vorherigen Tab wechseln."""
        n = self.tabs.count()
        if n < 2:
            return
        cur = self.tabs.currentIndex()
        nxt = (cur + (1 if forward else -1)) % n
        self.tabs.setCurrentIndex(nxt)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Shortcuts
        # Ctrl+S / Ctrl+Shift+S belong to the Datei menu actions, which are
        # window-scoped and so fire from a tool panel too. Registering them here
        # as well made both ambiguous, and Qt then delivers neither.
        sc_print = QShortcut(QKeySequence("Ctrl+P"), self)
        sc_print.activated.connect(self._print_current)

        # ── Obere Toolbar ────────────────────────────────────────────────────
        self._top_bar = QWidget()
        self._top_bar.setObjectName("workspaceToolbar")
        self._top_bar.setFixedHeight(34)
        top_bar = self._top_bar
        tbl = QHBoxLayout(top_bar)
        tbl.setContentsMargins(12, 0, 12, 0)
        tbl.setSpacing(4)

        self._preview_btn = QPushButton(tr("Vorschau"))
        self._preview_btn.clicked.connect(self._ensure_single_view)
        self._manage_btn = QPushButton(tr("Seiten verwalten"))
        self._manage_btn.setToolTip(tr("Seiten verwalten") + "  (Ctrl+Shift+O)")
        self._manage_btn.setEnabled(False)
        self._manage_btn.clicked.connect(self._manage_current)
        self._layout_btn = QPushButton(tr("Layout"))
        self._layout_btn.setVisible(False)  # The main window supplies this workspace.
        self._layout_btn.clicked.connect(self.layout_requested)
        for button in (self._preview_btn, self._manage_btn, self._layout_btn):
            button.setObjectName("workspaceButton")
            button.setCheckable(True)
            button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            tbl.addWidget(button)
        self._preview_btn.setChecked(True)

        self._viewer_info = QLabel("")
        self._viewer_info.setObjectName("dimLabel")
        self._viewer_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        tbl.addSpacing(12)
        tbl.addWidget(self._viewer_info, 1)


        # Shown once there is something to undo or redo.
        self._history_box = QWidget()
        self._history_box.setObjectName("workspaceHistoryBox")
        row = QHBoxLayout(self._history_box)
        row.setContentsMargins(0, 0, 8, 0)
        row.setSpacing(4)
        self._history_btns = []
        for glyph, label, redo in (("undo", tr("Rückgängig (Strg+Z)"), False),
                                   ("redo", tr("Wiederholen (Strg+Y)"), True)):
            button = NavigationButton(glyph, label)
            button.setObjectName("workspaceHistory")
            # The view keeps the keyboard, and an open text field its caret.
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _, redo=redo: self.history(redo))
            self._history_btns.append(button)
            row.addWidget(button)
        self._history_box.hide()
        tbl.addWidget(self._history_box)
        # Deferred, so that a change is read after it is complete.
        self._history_timer = QTimer(self)
        self._history_timer.setSingleShot(True)
        self._history_timer.timeout.connect(self._sync_history_buttons)
        AppState.get().history_changed.connect(self._history_timer.start)

        self._print_btn = QPushButton(tr("Drucken"))
        self._print_btn.setObjectName("workspacePrint")
        self._print_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._print_btn.setToolTip(tr("Drucken") + "  (Ctrl+P)")
        self._print_btn.setEnabled(False)
        self._print_btn.clicked.connect(self._print_current)
        tbl.addWidget(self._print_btn)

        layout.addWidget(top_bar)

        self.tabs = DocumentTabs()
        bar = self.tabs.tabBar()
        self.tabs.openRequested.connect(self.open_requested)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        # Cards already drag for reordering. The bar is a second, explicit drop
        # target: dropping there creates a tab instead of reordering the grid.
        # Also accept drops on the unoccupied part of the strip.
        bar.setAcceptDrops(True)
        bar.installEventFilter(self)
        self.tabs.setAcceptDrops(True)
        self.tabs.installEventFilter(self)

        layout.addWidget(self.tabs, 1)

        self._manage_tab = None
        self._toggle_in_progress     = False # reentrancy guard for _toggle_manage

        AppState.get().status_message.connect(self._on_status)

    def _history_view(self):
        """What on screen undo and redo act on, or None."""
        tab = self.tabs.currentWidget()
        if isinstance(tab, MergeOrderWidget):
            return tab
        if not isinstance(tab, PdfTab):
            return None
        if tab._stack.currentWidget() is not tab.single:
            return tab._manage_panel
        if self.active_tool_preview is not None:
            return self.active_tool_preview
        return None if self.tabs.pages.isHidden() else tab.single

    def history(self, redo=False):
        """Undo or redo in whatever is on screen, as Ctrl+Z / Ctrl+Y would."""
        view = self._history_view()
        if view is not None:
            view.history(redo)

    def _sync_history_buttons(self):
        view = self._history_view()
        state = view.history_state() if view is not None else (False, False)
        for button, possible in zip(self._history_btns, state):
            button.setEnabled(possible)
        self._history_box.setVisible(any(state))

    def _on_status(self, msg):
        pass  # Status wird in der Info-Leiste der SinglePageView angezeigt

    def _current(self):
        w = self.tabs.currentWidget()
        return w if isinstance(w, PdfTab) else None

    def eventFilter(self, obj, event):
        bar = self.tabs.tabBar()
        kind = event.type()
        if obj not in (bar, self.tabs):
            return super().eventFilter(obj, event)
        if kind == QEvent.Type.DragLeave:
            self.tabs.dismiss_drop_preview()
            return super().eventFilter(obj, event)
        if kind not in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            return super().eventFilter(obj, event)

        source = event.source()
        if not isinstance(source, (FileCard, PageCard)):
            return super().eventFilter(obj, event)
        strip = bar.parentWidget()
        position = event.position()
        in_strip = obj is bar or strip.y() <= position.y() < strip.y() + strip.height()
        x = position.x() + bar.x() if obj is bar else position.x() - strip.x()
        if in_strip:
            page_drag = isinstance(source, PageCard)
            # Use the live modifier state so Ctrl can be pressed or released
            # after the drag starts. The MIME text describes its initial state.
            copy = page_drag and bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if kind == QEvent.Type.Drop:
                index, _ = self.tabs.drop_position(x)
                accepted = self._drop_card_on_tab_bar(source, index, copy=copy)
                if accepted:
                    self.tabs.dismiss_drop_preview(self.tabs.currentWidget())
            else:
                self.tabs.show_drop_preview(x, self._tab_drop_label(source, copy=copy))
                accepted = True
            if accepted:
                if page_drag:
                    event.setDropAction(Qt.DropAction.CopyAction if copy else Qt.DropAction.MoveAction)
                    event.accept()
                else:
                    event.acceptProposedAction()
                return True
        self.tabs.dismiss_drop_preview()
        # Enter can arrive over the workspace before the cursor reaches the
        # strip. Accept it so Qt keeps delivering moves to the tab host.
        if kind == QEvent.Type.DragEnter:
            event.acceptProposedAction()
        else:
            event.ignore()
        return True

    def _tab_drop_label(self, card, *, copy=False):
        if isinstance(card, PageCard):
            tab = self._current()
            count = len(tab.model.selected) if tab is not None else 0
            label = tr("1 Seite") if count <= 1 else tr("{p0} Seiten").format(p0=count)
            return tr("Kopieren: {p0}").format(p0=label) if copy else label
        tab = self.tabs.currentWidget()
        selected = tab._grid._selected if isinstance(tab, MergeOrderWidget) else ()
        count = len(selected) if card.pos in selected else 1
        return tr("1 Datei") if count == 1 else tr("{p0} Dateien").format(p0=count)

    def _drop_card_on_tab_bar(self, card, index=None, *, copy=False):
        """Use the actual drag source, not the positional text MIME payload.

        Both grids encode positions as plain text for their own reordering, so
        that text alone cannot tell a page from a file (or identify its tab).
        """
        if isinstance(card, FileCard):
            grid = card.parent()
            while grid is not None and not isinstance(grid, FileGrid):
                grid = grid.parent()
            owner = grid.parent() if grid is not None else None
            while owner is not None and not isinstance(owner, MergeOrderWidget):
                owner = owner.parent()
            if owner is None or self.tabs.indexOf(owner) < 0 or owner._busy:
                return False
            positions = (grid._selected if card.pos in grid._selected
                         else {card.pos})
            paths = [grid._paths[i] for i in sorted(positions)
                     if 0 <= i < len(grid._paths)]
            if not paths:
                return False
            # A source can disappear after its card was created. A normal open
            # filters missing files, but moving a selection must be all-or-none:
            # otherwise the missing cards are removed without reaching the new tab.
            try:
                destination = self.show_merge_tab(paths, dedupe=False, index=index,
                                                  require_all=True)
            except Exception as exc:
                logging.exception("file-card drop could not open a destination")
                AppState.get().status_message.emit(tr('Fehler: {p0}').format(p0=exc))
                return False
            if destination is None:
                return False
            owner._save_history()
            grid._selected = set(positions)
            grid.remove_selected()
            if not grid.get_paths():
                self._close_tab(self.tabs.indexOf(owner))
            return True
        if isinstance(card, PageCard):
            grid = card.parent()
            while grid is not None and not isinstance(grid, PageGrid):
                grid = grid.parent()
            for i in range(self.tabs.count()):
                tab = self.tabs.widget(i)
                if (isinstance(tab, PdfTab) and tab._manage_panel is not None
                        and tab._manage_panel.grid is grid
                        and tab._stack.currentWidget() is not tab.single):
                    def open_tab(path, title):
                        return self._open_result_tab(path, title, index=index)

                    if not tab._manage_panel.open_selection_in_new_tab(open_tab, move=not copy):
                        return False
                    if not tab.model.order:
                        self._close_tab(self.tabs.indexOf(tab))
                    return True
        return False

    def _open(self, path=None):
        from tools.multi_open import (ALL_EXTS, IMAGE_EXTS, OFFICE_EXTS, POSTSCRIPT_EXTS,
                                      file_dialog_filter)
        if not path:
            path, _ = QFileDialog.getOpenFileName(
                self, tr("Datei oeffnen"), "", file_dialog_filter())
        if not path: return

        # Everything below assumes a readable file. Opening one that vanished
        # between being picked and being read (a stale "recent file", a removed
        # USB stick) used to fall through to the PDF parser and raise inside a
        # slot, which aborts the process rather than showing anything.
        if not os.path.isfile(path):
            QMessageBox.warning(self, tr("Datei nicht gefunden"),
                                tr('Die Datei existiert nicht mehr:\n{p0}').format(p0=path))
            return

        ext = os.path.splitext(path)[1].lower()
        if ext not in ALL_EXTS:
            QMessageBox.warning(
                self, tr("Format nicht unterstuetzt"),
                tr('Folio kann "{p0}" nicht oeffnen.').format(p0=ext or "?"))
            return

        if ext in IMAGE_EXTS | OFFICE_EXTS | POSTSCRIPT_EXTS:
            # Every single input follows the same isolated conversion path as
            # batch opens, including its cleanup on conversion failure.
            self._viewer_info.setText(
                tr('Konvertiere {p0} …').format(p0=os.path.basename(path)))
            QApplication.setOverrideCursor(Qt.CursorShape.BusyCursor)
            QApplication.processEvents()
            try:
                return self._open_converted(path)
            finally:
                QApplication.restoreOverrideCursor()
                self._update_toolbar()

        return self._add_pdf_tab(path)

    def _open_converted(self, path):
        """Convert one input with the shared input converter."""
        import tempfile
        from tools.multi_open import convert_to_pdf
        tmp_dir = tempfile.mkdtemp(prefix="folio_")
        try:
            converted = convert_to_pdf(path, tmp_dir)
        except Exception as e:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            QMessageBox.warning(self, tr("Konvertierung fehlgeschlagen"), str(e))
            return None
        try:
            tab = self._add_pdf_tab(converted)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        if tab is None or os.path.abspath(converted) == os.path.abspath(path):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        else:
            # A copied page can outlive its tab, so retain its source until exit.
            atexit.register(shutil.rmtree, tmp_dir, ignore_errors=True)
        return tab

    def _add_pdf_tab(self, path):
        from tools.pdf_access import ensure_openable
        # A file that genuinely needs a password gets asked about, once, with an
        # explanation — and is worked on as a decrypted copy from here on. A
        # restricted one, which is most of what people call password-protected,
        # needs nothing and is not asked about.
        opened = ensure_openable(path, self)
        if opened is None:
            return              # cancelled at the password prompt
        newly_unlocked = opened != path
        path = opened
        # A damaged, encrypted or truncated PDF makes this raise. Unhandled in a
        # slot, PyQt takes the whole process down — so a single bad file killed
        # the app instead of reporting one failed open.
        try:
            tab = PdfTab(path)
        except Exception as e:
            logging.exception("open failed: %s", path)
            if newly_unlocked:
                from tools.pdf_access import discard_unlocked_copy
                discard_unlocked_copy(path)
            QMessageBox.critical(
                self, tr("Datei konnte nicht geoeffnet werden"),
                tr('{p0}\n\n{p1}').format(p0=os.path.basename(path), p1=e))
            return
        tab.open_result_tab = self._open_result_tab
        name = os.path.basename(path)
        idx = self.tabs.addTab(tab, name)
        self.tabs.setTabToolTip(idx, name)
        self.tabs.setCurrentIndex(idx)
        AppState.get().open_pdf(path)
        self.focus_page_view()
        self.tab_opened.emit()
        self.tabs_changed.emit()
        return tab

    def focus_page_view(self):
        """Give the page view the keyboard, once it is actually on screen.

        Two reasons this is not simply setFocus() here. addTab on an empty
        tab bar makes the new tab current by itself, so setCurrentIndex is a
        no-op and _on_tab_changed — which is where focus was being set — never
        runs for the first file opened. And even when it does run, the widget
        is not visible yet at that moment, and Qt drops focus set on a widget
        that cannot take it.

        The result was that after opening a file the arrow keys did nothing
        until the preview had been clicked, because the keys were still going
        to whatever was focused before — usually the Öffnen button.
        """
        def _focus():
            # A zero-delay callback can outlive the panel or run while its tab
            # bar has already been destroyed during Qt's child teardown.
            if (sip.isdeleted(self) or sip.isdeleted(self.tabs) or
                    sip.isdeleted(self.tabs._bar)):
                return
            widget = self._current()
            if widget is not None and not sip.isdeleted(widget) and widget.isVisible():
                view = widget.single._view
                if not sip.isdeleted(view) and view.isVisible():
                    view.setFocus()
        QTimer.singleShot(0, _focus)

    def open_file(self, path):
        tab = self._open(path)
        # Persist last opened file for the "reopen on startup" setting — but
        # only when it actually opened. Remembering a file that failed meant the
        # next start reopened it and failed again, every time.
        if tab is None:
            return
        try:
            from PyQt6.QtCore import QSettings
            QSettings("Folio", "Folio").setValue("general/last_file", path)
        except Exception:
            logging.debug("could not record the last opened file", exc_info=True)

    def _open_tool_result(self, path, title):
        # A request is not an opened result until PdfTab has accepted it.
        if self._open_result_tab(path, title) is not None:
            AppState.get().status_message.emit(
                tr('Ergebnis geöffnet: {p0}').format(p0=title))

    def _open_result_tab(self, path, title, *, index=None):
        # Reached from AppState.result_ready, i.e. from a tool that just wrote a
        # file. If that file is unreadable this raises inside a slot and takes
        # the process with it — the tool's own error handling never sees it.
        try:
            tab = PdfTab(path)
        except Exception as e:
            logging.exception("result tab failed: %s", path)
            QMessageBox.critical(
                self, tr("Ergebnis konnte nicht geoeffnet werden"),
                tr('{p0}\n\n{p1}').format(p0=os.path.basename(path), p1=e))
            return
        tab.open_result_tab = self._open_result_tab
        idx = self.tabs.addTab(tab, title, index=index)
        self.tabs.setTabToolTip(idx, title)
        self.tabs.setCurrentIndex(idx)
        self.tab_opened.emit()
        self.tabs_changed.emit()
        return tab

    def can_close_text_edits(self, idx):
        tab = self.tabs.widget(idx)
        if not isinstance(tab, PdfTab) or not tab.model or not tab.model.order:
            return True
        draft = tab.single.has_unapplied_text()
        if not draft and not tab.single.has_unsaved_text():
            return True
        self.tabs.setCurrentIndex(idx)
        if self.switch_to_viewer:
            self.switch_to_viewer()
        if draft:
            return False
        buttons = QMessageBox.StandardButton
        question = tr("Änderungen an „{name}“ vor dem Schließen speichern?").format(
            name=os.path.basename(tab.pdf_path))
        answer = QMessageBox.question(self, tr("Text bearbeiten"), question,
                                      buttons.Save | buttons.Discard | buttons.Cancel, buttons.Save)
        if answer == buttons.Save:
            self._save_current()
            return not tab.single.has_unsaved_text()
        return answer == buttons.Discard

    def _close_tab(self, idx):
        if not self.can_close_text_edits(idx):
            return
        w = self.tabs.widget(idx)
        # Whatever this tab (or a dialog it owns) put on the pool stops here.
        try:
            from tools.jobs import cancel_owner
            cancel_owner(w)
            for child in w.findChildren(QWidget):
                cancel_owner(child)
        except Exception:
            logging.debug("closing a tab: cancelling its jobs failed", exc_info=True)
        if isinstance(w, PdfTab):
            w.cancel_render_work()
            _ThumbnailCache.evict_tab(w.pdf_path)
            _FullPageCache.evict_tab(w.pdf_path)
            # …and the parsed document behind them. A loaded page of a
            # large PDF is hundreds of megabytes; holding one for a tab
            # that is gone is the largest single thing this app can leak.
            try:
                if w.pdf_path and os.path.isfile(w.pdf_path):
                    release(w.pdf_path)
            except Exception:
                logging.exception("close: releasing the cached document failed")
            # And the flattened copy the tools were reading. It is a whole
            # document in the temp directory; nothing used to remove it, so a
            # counter that opens a hundred files a day left a hundred copies
            # of customer work behind it.
            try:
                from tools._base import discard_snapshots_for
                discard_snapshots_for(w.pdf_path)
            except Exception:
                logging.debug("close: removing the view snapshot failed",
                              exc_info=True)
            # A decrypted copy can be retired here, but a worker or copied
            # page may still need it after this tab is gone.
            try:
                from tools.pdf_access import discard_unlocked_copy
                if not any(i != idx and isinstance(self.tabs.widget(i), PdfTab)
                           and self.tabs.widget(i).pdf_path == w.pdf_path
                           for i in range(self.tabs.count())):
                    discard_unlocked_copy(w.pdf_path)
            except Exception:
                logging.debug("close: removing the decrypted copy failed",
                              exc_info=True)
        elif isinstance(w, MergeOrderWidget):
            # Closing the preview discards its conversions — unless one is still
            # running, in which case the worker is still writing in there.
            if w.tmp_dir and not w._busy:
                try: shutil.rmtree(w.tmp_dir, ignore_errors=True)
                except Exception: pass   # as above — the directory is temporary either way
        self.tabs.removeTab(idx)
        self.tabs_changed.emit()

    def get_tab_names(self):
        """Gibt Liste von (idx, name, is_current) für alle PDF-Tabs zurück."""
        result = []
        current = self.tabs.currentIndex()
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, PdfTab):
                name = self.tabs.tabText(i).strip()
                result.append((i, name, i == current))
        return result

    def switch_to_tab(self, idx):
        self.tabs.setCurrentIndex(idx)

    def _manage_current(self):
        # Reuse _toggle_manage so the button works as a proper toggle,
        # exiting manage mode when clicked while already inside it.
        self._toggle_manage()

    def show_merge_tab(self, file_paths, *, dedupe=True, index=None, require_all=False):
        """Preview for several picked files, shown as a tab in the same style as
        the page manager: sort them, then either merge them into one document or
        open them as separate tabs."""
        import tempfile
        file_paths = list(file_paths)
        if require_all:
            missing = next((p for p in file_paths if not os.path.isfile(p)), None)
            if missing is not None:
                AppState.get().status_message.emit(
                    tr('Die Datei existiert nicht mehr:\n{p0}').format(p0=missing))
                return None
        else:
            file_paths = [p for p in file_paths if os.path.isfile(p)]
        if not file_paths:
            return
        logging.debug(f"show_merge_tab: {len(file_paths)} Dateien: {file_paths}")

        # A repeat call with the same files is a double click or a re-sent open
        # request, not a second job. Raise the tab that is already open instead
        # of stacking an identical one behind it — that stack was how a fast
        # click ended up merging twice at once.
        if dedupe:
            for i in range(self.tabs.count()):
                w = self.tabs.widget(i)
                if isinstance(w, MergeOrderWidget) and w.source_paths == file_paths:
                    self.tabs.setCurrentIndex(i)
                    return w

        widget = MergeOrderWidget(file_paths)   # records file_paths as source_paths
        # One conversion directory per tab. A single panel-wide one was wiped by
        # whichever merge tab was cancelled first, taking the output another tab
        # was still using with it.
        widget.tmp_dir = tempfile.mkdtemp(prefix="folio_")
        idx = self.tabs.addTab(widget, tr("  📂  Dateien oeffnen  "), index=index)
        self.tabs.setCurrentIndex(idx)
        self._manage_btn.setEnabled(False)
        self._print_btn.setEnabled(False)
        self._viewer_info.setText(tr("Dateien sortieren, zusammenfuehren oder einzeln oeffnen"))

        def _on_confirmed(paths):
            logging.debug(f"_on_confirmed empfangen: {len(paths)} Dateien")
            self._do_convert_and_merge(paths, widget)

        def _on_separately(paths):
            self._do_convert_and_open(paths, widget)

        def _on_cancelled():
            wi = self.tabs.indexOf(widget)
            if wi >= 0:
                self.tabs.removeTab(wi)
            self._update_toolbar()
            try: shutil.rmtree(widget.tmp_dir, ignore_errors=True)
            except Exception: pass   # ignore_errors already handles the file-level failures

        widget.merge_confirmed.connect(_on_confirmed)
        widget.open_separately.connect(_on_separately)
        widget.cancelled.connect(_on_cancelled)
        return widget

    def _start_conversion(self, file_paths, merge_widget, on_done):
        """Convert the picked files to PDF in the merge tab's own temp dir and
        hand the results to `on_done(pdfs, failures)`. Shared by merge and
        open-separately.

        The conversion is a plain function on a pool job now. It used to be a
        QThread whose reference the panel had to keep alive by hand, in a set,
        until QThread.finished said the thread had really stopped — get that
        wrong and Qt aborts the process. tools/jobs.py owns the job instead, and
        it is tied to the merge tab so closing the tab stops it.
        """
        from tools.multi_open import convert_files
        self._viewer_info.setText(tr("Konvertiere Dateien..."))
        # Tab-Titel via Widget-Referenz setzen (sicher gegen Index-Shifts)
        wi = self.tabs.indexOf(merge_widget)
        if wi >= 0:
            self.tabs.setTabText(wi, tr("  ⏳  Konvertiere...  "))

        # A file that cannot be converted is dropped from the result, so
        # convert_files hands back which ones and why — the user is told rather
        # than left with a document quietly missing pages.
        return submit(
            lambda job: convert_files(file_paths, merge_widget.tmp_dir, job),
            owner=merge_widget, name="convert-files",
            on_progress=self._viewer_info.setText,
            on_done=lambda result: on_done(result[0], result[1]))

    def _report_conversion_failures(self, failures):
        """Never let files vanish from a merge in silence."""
        if not failures:
            return
        detail = "\n".join(f"{os.path.basename(p)}  —  {m}" for p, m in failures)
        logging.error("conversion failed:\n%s", detail)
        AppState.get().status_message.emit(
            tr('{p0} Datei(en) konnten nicht konvertiert werden').format(p0=len(failures)))
        QMessageBox.warning(
            self, tr("Nicht konvertierte Dateien"),
            tr("Diese Dateien fehlen im Ergebnis:\n\n{p0}").format(p0=detail))

    def _conversion_failed(self, merge_widget, failures=()):
        """No file survived conversion — put the tab back the way it was so the
        user can change the list and try again instead of being stuck."""
        self._viewer_info.setText(tr("Fehler: Keine Dateien konvertiert"))
        wi = self.tabs.indexOf(merge_widget)
        if wi >= 0:
            self.tabs.setTabText(wi, tr("  ✗  Fehler  "))
        merge_widget.set_busy(False)
        self._report_conversion_failures(failures)

    def _do_convert_and_merge(self, file_paths, merge_widget):
        """Konvertiert Dateien und fuegt sie zusammen."""
        logging.debug(f"_do_convert_and_merge: {len(file_paths)} Dateien")

        def _on_done(pdfs, failures):
            valid = [p for p in pdfs if p]
            if not valid:
                self._conversion_failed(merge_widget, failures)
                return
            try:
                from pypdf import PdfReader, PdfWriter
                from tools.pagebox import check_form_field_collisions
                with closing(PdfWriter()) as writer:
                    # Append whole documents, not individual pages: add_page
                    # drops the catalog's AcroForm and its editable fields.
                    field_names = set()
                    field_owners = {}
                    for path in valid:
                        with PdfReader(path, strict=False) as reader:
                            names = set((reader.get_fields() or {}).keys())
                            duplicates = field_names & names
                            if duplicates:
                                # Same-name fields from different documents
                                # otherwise become ambiguous in the result.
                                raise ValueError(tr(
                                    'Formularfeld „{p0}“ kommt in mehreren Dateien vor. '
                                    'Bitte vor dem Zusammenführen umbenennen oder reduzieren.'
                                ).format(p0=sorted(duplicates)[0]))
                            field_names.update(names)
                            seen_trees = {}
                            for page in reader.pages:
                                check_form_field_collisions(page, path, field_owners, seen_trees)
                            writer.append(reader, import_outline=False)
                    out = os.path.join(merge_widget.tmp_dir, "zusammengefuehrt.pdf")
                    with open(out, "wb") as f:
                        writer.write(f)
            except Exception as e:
                logging.exception("merge failed")
                self._viewer_info.setText(tr('Fehler: {p0}').format(p0=e))
                merge_widget.set_busy(False)
                return
            wi = self.tabs.indexOf(merge_widget)
            if wi >= 0:
                self.tabs.removeTab(wi)
            self._open_result_tab(out, tr("Zusammengefuehrt"))
            self._update_toolbar()
            self._report_conversion_failures(failures)

        self._start_conversion(file_paths, merge_widget, _on_done)

    def _do_convert_and_open(self, file_paths, merge_widget):
        """"Einzeln oeffnen" — same conversion as the merge, but every file
        becomes its own tab instead of one combined document."""
        logging.debug(f"_do_convert_and_open: {len(file_paths)} Dateien")

        def _on_done(pdfs, failures):
            valid = [p for p in pdfs if p]
            if not valid:
                self._conversion_failed(merge_widget, failures)
                return
            wi = self.tabs.indexOf(merge_widget)
            if wi >= 0:
                self.tabs.removeTab(wi)
            failures = list(failures)
            for path in valid:
                try:
                    self._open(path)
                except Exception as e:
                    logging.exception("open failed: %s", path)
                    failures.append((path, str(e)))
            self._update_toolbar()
            self._report_conversion_failures(failures)

        self._start_conversion(file_paths, merge_widget, _on_done)

    def _update_toolbar(self):
        tab = self._current()
        if tab and isinstance(tab, PdfTab):
            self._manage_btn.setEnabled(True)
            self._print_btn.setEnabled(True)
            self._viewer_info.clear()
        else:
            self._manage_btn.setEnabled(False)
            self._print_btn.setEnabled(False)
            self._viewer_info.setText("")

    def _print_current(self):
        tab = self._current()
        if tab: tab._print()

    def _save_current(self):
        """Ctrl+S — aktuellen Tab am Originalpfad speichern."""
        tab = self._current()
        if not tab or tab.single.has_unapplied_text(): return
        try:
            tab.save_to(tab.pdf_path)
            self._retarget_tab(tab, tab.pdf_path)
            if not tab.in_manage_mode():
                tab.single.refresh()
            AppState.get().status_message.emit(
                tr('Gespeichert: {p0}').format(p0=os.path.basename(tab.pdf_path)))
        except Exception as e:
            AppState.get().status_message.emit(f"Speicherfehler: {e}")

    def _save_as_current(self):
        """Ctrl+Shift+S — save under a new name.

        With pages picked in the page manager this saves *those pages only*; it
        used to write the whole document and ignore the selection entirely. The
        selection is honoured only while the manager is actually on screen, so a
        selection left behind from an earlier visit cannot silently truncate an
        ordinary Save As."""
        tab = self._current()
        if not tab or tab.single.has_unapplied_text(): return
        uids     = tab.selected_uids() if tab.in_manage_mode() else []
        subset   = bool(uids) and len(uids) < len(tab.model.order)
        stem, ext = os.path.splitext(tab.pdf_path)
        suggested = f"{stem}_auswahl{ext or '.pdf'}" if subset else tab.pdf_path
        title = tr('Auswahl speichern als ({p0} Seiten)').format(p0=len(uids)) \
                if subset else tr("Speichern als")
        path, selected_filter = QFileDialog.getSaveFileName(
            self, title, suggested,
            ';;'.join(f.dialog_filter() for f in export_formats()))
        if not path: return
        try:
            chosen_path = path
            path, fmt = resolve_export(path, selected_filter)
        except ValueError as e:
            QMessageBox.warning(self, tr("Speichern als"), str(e))
            return
        if fmt.key != 'pdf':
            self._export_current(tab, path, fmt, uids if subset else None,
                                 overwrite_confirmed=(path == chosen_path))
            return
        try:
            tab.save_to(path, uids=uids if subset else None)
            name = os.path.basename(path)
            if subset:
                # An export of part of the document — the tab still shows the
                # whole thing, so it keeps its own file.
                AppState.get().status_message.emit(
                    tr('{p0} Seite(n) gespeichert als: {p1}').format(p0=len(uids), p1=name))
                return
            self._retarget_tab(tab, path)
            AppState.get().open_pdf(path)
            AppState.get().status_message.emit(tr('Gespeichert als: {p0}').format(p0=name))
        except Exception as e:
            # save_to stages its PDF atomically. Deleting the destination here
            # would delete the user's previous file after a failed save.
            AppState.get().status_message.emit(f"Speicherfehler: {e}")

    def export_copy(self, fmt, *, dpi, quality, compression):
        """Pick the destination for the format already chosen in the tool."""
        tab = self._current()
        if tab is None or not tab.model.order:
            raise ValueError(tr('Keine PDF geladen.'))
        if tab.single.has_unapplied_text():
            raise ValueError(tr("Textänderung übernehmen oder abbrechen."))
        active = getattr(tab, '_export_job', None)
        if active is not None and not active.is_finished:
            raise RuntimeError(tr("Vorgang läuft bereits — bitte warten."))
        extension = '.' + fmt.extensions[0]
        stem = os.path.splitext(tab.pdf_path)[0]
        path, _ = QFileDialog.getSaveFileName(
            self, tr('Datei exportieren'), stem + ('_export' if fmt.key == 'pdf' else '') + extension,
            fmt.dialog_filter(), options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        if os.path.splitext(path)[1].lower().lstrip('.') not in fmt.extensions:
            path += extension
        uids = (tab.selected_uids() or None) if tab.in_manage_mode() else None
        self._export_current(tab, path, fmt, uids, dpi=dpi, quality=quality,
                             compression=compression)

    def _export_current(self, tab, path, fmt, uids=None, *, overwrite_confirmed=False,
                        dpi=None, quality=95, compression=None):
        # Capture the view before starting a worker. An image/Office export is
        # a copy; it must not rebase the PDF tab or clear its unsaved edits.
        active = getattr(tab, '_export_job', None)
        if active is not None and not active.is_finished:
            return
        wanted = set(uids) if uids is not None else None
        sources = tuple((*tab.model.page_source(uid, tab.pdf_path),
                         tab.model.get_rotation(uid)) for uid in tab.model.order
                        if wanted is None or uid in wanted)
        targets = output_paths(path, fmt, len(sources))
        if fmt.per_page and len(targets) > 1:
            text = tr('Jede Seite wird als eigene Datei gespeichert:\n{p0}\n…\n{p1}').format(
                p0=os.path.basename(targets[0]), p1=os.path.basename(targets[-1]))
            if any(os.path.lexists(p) for p in targets):
                text += '\n\n' + tr('Vorhandene Dateien überschreiben?')
            if QMessageBox.question(self, tr("Speichern als"), text,
                                    QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                                    QMessageBox.StandardButton.Ok) != QMessageBox.StandardButton.Ok:
                return
        elif os.path.lexists(path) and (not overwrite_confirmed or
                                        (os.path.islink(path) and not os.path.exists(path))):
            # The picker may have confirmed a different suffix before we
            # corrected it to the format selected in its dropdown. A dangling
            # symlink can also evade the picker's normal existence check.
            if QMessageBox.question(self, tr("Speichern als"),
                                    tr('Vorhandene Dateien überschreiben?'),
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        if dpi is None and fmt.backend == 'image':
            dpi, ok = QInputDialog.getInt(self, tr('Bildexport'), tr('Auflösung (DPI):'),
                                         300, 72, 600)
            if not ok:
                return
        progress = QProgressDialog(tr('Datei wird konvertiert …'), tr('Abbrechen'), 0, 0, self)
        progress.setWindowTitle(tr('Speichern als'))
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.show()
        tab._export_progress = progress

        def alive():
            return not sip.isdeleted(self) and not sip.isdeleted(tab) and not sip.isdeleted(progress)

        def finished():
            if not sip.isdeleted(progress):
                progress.close()
                progress.deleteLater()

        def done(paths):
            if alive():
                AppState.get().status_message.emit(
                    tr('Exportiert: {p0} Datei(en)').format(p0=len(paths)))

        def error(exc):
            if alive() and not isinstance(exc, Cancelled):
                progress.hide()
                QMessageBox.warning(self, tr('Speichern als'), str(exc))

        def report(message):
            if alive():
                progress.setLabelText(message)

        leases = ()
        try:
            leases = lease_unlocked_copies(source for source, _, _ in sources)
            tab._export_job = submit(
                lambda job: export_document(sources, path, fmt, Progress(job), dpi or 300,
                                            quality=quality, compression=compression),
                owner=tab, name='export-document', on_done=done, on_error=error,
                on_progress=report, on_finished=finished,
                on_cleanup=lambda: release_unlocked_copies(leases))
        except Exception:
            release_unlocked_copies(leases)
            finished()
            raise
        progress.canceled.connect(tab._export_job.cancel)

    def _retarget_tab(self, tab, path):
        """Point a tab at the file just written for it.

        The model must be re-based, not just re-pathed. save_to() writes the
        pages in display order with rotations baked in, so in the new file page
        i *is* order position i — while src/foreign_src still held indexes into
        the old sources and rotations still asked for a turn already applied.
        Re-pathing alone made a reordered or rotated document show the wrong
        pages after Save As."""
        model = tab.model
        tab.single.reset_page_edits()
        tab.pdf_path        = path
        tab.single.pdf_path = path
        model.src         = {uid: i for i, uid in enumerate(model.order)}
        model.foreign_src = {}
        model.rotations   = {}
        if tab._manage_panel is not None:
            panel = tab._manage_panel
            panel.reset_after_save(path)
        idx  = self.tabs.indexOf(tab)
        name = os.path.basename(path)
        if idx >= 0:
            self.tabs.setTabText(idx, name)
            self.tabs.setTabToolTip(idx, name)
        if self.tabs.currentWidget() is tab:
            # Save As changes the open document's identity as well as its tab
            # title. Keep tool file bars and the preview status bars in sync.
            AppState.get().open_pdf(path)

    def _on_tab_changed(self, idx):
        self._history_timer.start()
        if self._manage_tab is not None:
            old_tab = self._manage_tab
            old_tab._leave_manage_view()
            old_tab._on_manage_exit = None
            self._manage_tab = None
            self._sync_workspace_buttons()
            if self.show_sidebar:
                self.show_sidebar()

        # ── Memory management: freeze outgoing tab, resume incoming tab ────────
        # Cancel pre-render tasks for ALL non-active tabs to stop them burning
        # cache slots that belong to the tab the user is actually looking at.
        active_widget = self.tabs.currentWidget()
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            if isinstance(tab, PdfTab) and tab is not active_widget:
                for t in list(tab.single._prerender_tasks):
                    t.cancel()
                tab.single._prerender_tasks.clear()
                # Its rendered pages stay. They used to be thrown away here,
                # every page but the one it was showing, on the reasoning that
                # "it can re-render quickly when the user switches back" — which
                # is true of a text page and false of the ones this application
                # exists for: seconds each, and a document's worth of them.
                #
                # That was written when the cache held six entries and evicting
                # another tab was the only way to make room. It is bounded by
                # memory now, and _priority_evict already drops other tabs first
                # when room is actually needed. Throwing the work away before
                # anything asks for the space just means doing it twice.

        w = active_widget
        if isinstance(w, PdfTab):
            _set_active(w.pdf_path, w.single._current)
            state = AppState.get()
            # Tool previews resolve the page source as soon as pdf_changed
            # fires. The outgoing tab may have a completely different order.
            state.page_model = w.model
            state.open_pdf(w.pdf_path)
            state.current_page = w.single._current
            self._manage_btn.setEnabled(True)
            self._print_btn.setEnabled(True)
            self._viewer_info.clear()
            self.focus_page_view()
        elif isinstance(w, MergeOrderWidget):
            if self.switch_to_viewer:
                self.switch_to_viewer()
            self._manage_btn.setEnabled(False)
            self._print_btn.setEnabled(False)
            self._viewer_info.setText(tr("Dateien sortieren, zusammenfuehren oder einzeln oeffnen"))
            w.setFocus()
        else:
            self._manage_btn.setEnabled(False)
            self._print_btn.setEnabled(False)
            self._viewer_info.setText("")
        if not isinstance(w, PdfTab):
            _set_active("", 0)
            state = AppState.get()
            state.page_model = None
            state.open_pdf("")
            state.current_page = 0
        self._sync_sidebar()

    def _sync_sidebar(self):
        """The merge preview brings its own sidebar. The app's tool nav sitting
        next to it made two stacked sidebars, the left one offering tools that
        do not apply to the view — so it steps aside for that tab, exactly as it
        does for the page manager."""
        w = self.tabs.currentWidget()
        if isinstance(w, MergeOrderWidget):
            if self.hide_sidebar: self.hide_sidebar()
        elif self._manage_tab is None:   # manage mode owns it there
            if self.show_sidebar: self.show_sidebar()
