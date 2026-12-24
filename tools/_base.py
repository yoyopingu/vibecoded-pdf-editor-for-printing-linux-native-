"""
BasePanel v3
============
- Liest aktuelle PDF aus AppState (kein eigener Datei-Dialog nötig)
- Scrollbar damit Inhalte nie abgeschnitten werden
- Alles auf Main-Thread — keine Crashes
- Ergebnisse werden automatisch in neuem Tab geöffnet
"""
import logging
import os
import tempfile
import threading
import traceback
import uuid
from PyQt6 import sip
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFileDialog, QListWidget, QListWidgetItem, QFrame, QGroupBox,
    QAbstractItemView, QAbstractSpinBox, QLineEdit, QPlainTextEdit,
    QScrollArea, QApplication, QSizePolicy, QComboBox, QSplitter
)
from PyQt6.QtCore import Qt, QEvent, pyqtSignal
from tools.app_state import AppState, theme_color
from tools.i18n      import tr
from tools.pagebox   import write_view_pages
from tools.pdf_access import is_locked
from tools.theme      import _TV, _register_themed


_VIEW_SNAPSHOTS: dict = {}     # model signature -> flattened temp PDF
_SNAPSHOT_PATHS: set = set()   # the values above, for "is this path one of ours?"
_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_LEASES: dict = {}    # path -> jobs currently reading it
_RETIRED_SNAPSHOTS: set = set()  # removed from cache, still in use


def _remember_snapshot(sig, path):
    _VIEW_SNAPSHOTS[sig] = path
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_PATHS.add(path)


def _forget_snapshot(sig):
    """Drop one cache entry, deferring deletion while a job reads it."""
    path = _VIEW_SNAPSHOTS.pop(sig, None)
    if path is not None:
        with _SNAPSHOT_LOCK:
            _SNAPSHOT_PATHS.discard(path)
            if _SNAPSHOT_LEASES.get(path, 0):
                _RETIRED_SNAPSHOTS.add(path)
            else:
                _remove_snapshot(path)
    return path


def _remove_snapshot(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logging.debug("could not remove the view snapshot %s", path, exc_info=True)


def _lease_snapshots(paths):
    """Keep managed inputs alive until a job finishes, even after tab closure."""
    unique = tuple(dict.fromkeys(paths))
    with _SNAPSHOT_LOCK:
        for path in unique:
            if not os.path.isfile(path):
                raise FileNotFoundError(path)
        leased = tuple(path for path in unique
                       if path in _SNAPSHOT_PATHS or path in _RETIRED_SNAPSHOTS)
        for path in leased:
            _SNAPSHOT_LEASES[path] = _SNAPSHOT_LEASES.get(path, 0) + 1
    return leased


def _release_snapshots(paths):
    with _SNAPSHOT_LOCK:
        for path in paths:
            count = _SNAPSHOT_LEASES[path] - 1
            if count:
                _SNAPSHOT_LEASES[path] = count
            else:
                del _SNAPSHOT_LEASES[path]
                if path in _RETIRED_SNAPSHOTS:
                    _RETIRED_SNAPSHOTS.remove(path)
                    _remove_snapshot(path)


def _lease_source_paths(paths):
    """Lease both flattened views and decrypted inputs used by a reader."""
    from tools.pdf_access import lease_unlocked_copies
    paths = tuple(paths)
    snapshots = _lease_snapshots(paths)
    try:
        unlocked = lease_unlocked_copies(paths)
    except Exception:
        _release_snapshots(snapshots)
        raise
    return snapshots, unlocked


def _release_source_paths(leases):
    from tools.pdf_access import release_unlocked_copies
    snapshots, unlocked = leases
    _release_snapshots(snapshots)
    release_unlocked_copies(unlocked)


def snapshot_dir():
    """Where the flattened copies live."""
    from tools.temp_ownership import private_temp_dir
    return private_temp_dir("view")


def discard_snapshots_for(base_path):
    """Delete the flattened copies made of one document.

    Called when its tab closes. Nothing used to: a snapshot was only ever
    replaced, by the next snapshot of the same document, so closing a tab left
    its copy behind and quitting left every copy behind. They are whole
    documents — a customer's file, sitting in the temp directory of a shared
    machine long after the job went out of the door — and on a counter that
    opens a hundred files a day it is the largest thing this application
    leaves lying around.
    """
    if not base_path:
        return
    for sig in [s for s in _VIEW_SNAPSHOTS if s[0] == base_path]:
        _forget_snapshot(sig)


def discard_all_snapshots():
    """Delete every flattened copy this process made. For shutdown."""
    for sig in list(_VIEW_SNAPSHOTS):
        _forget_snapshot(sig)


def sweep_orphan_snapshots():
    """Remove tagged snapshots only when their owning process is gone."""
    from tools.temp_ownership import abandoned_by_dead_process, check_private_dir
    try:
        directory = snapshot_dir()
        check_private_dir(directory)
        for name in os.listdir(directory):
            if not abandoned_by_dead_process(name, "view"):
                continue
            path = os.path.join(directory, name)
            with _SNAPSHOT_LOCK:
                if path not in _SNAPSHOT_PATHS and path not in _RETIRED_SNAPSHOTS:
                    _remove_snapshot(path)
    except FileNotFoundError:
        pass                    # nothing has ever been written
    except Exception:
        logging.debug("could not sweep the view snapshots", exc_info=True)


def _model_signature(model, base_path):
    """Everything about a PageModel that changes the document a tool should see."""
    paths = {base_path}
    paths.update(model.foreign_src[uid][0] for uid in model.order
                 if uid in model.foreign_src)
    revisions = []
    for path in sorted(paths):
        stat = os.stat(path)
        revisions.append((path, stat.st_dev, stat.st_ino, stat.st_size,
                          stat.st_mtime_ns, stat.st_ctime_ns))
    return (base_path,
            tuple(model.order),
            tuple(sorted(model.src.items())),
            tuple(sorted((u, r) for u, r in model.rotations.items() if r)),
            tuple(sorted(model.foreign_src.items())), tuple(revisions))


def ensure_view_snapshot(base_path: str) -> str:
    """Path to a PDF that matches what "Seiten verwalten" is showing, writing
    one first if there is not one already.

    Named for the write, because there is one. The old name, displayed_pdf,
    read like an accessor and hid that calling it can put a file in the
    temp directory.

    Tools used to process the file on disk, but the page manager keeps the page
    order, the rotations, pages pulled in from other tabs and inserted blanks in
    an in-memory PageModel — the file only catches up when the user saves. A
    booklet built from a document whose pages had been reordered was therefore
    imposed from the *old* order, and "Leere Seite einfuegen" (which appends the
    blank to the end of the file and only records where it should appear) put
    that blank on the back of the cover.

    Returns `base_path` untouched when the model is a plain 1:1 view of the file
    — the common case, so nothing is written — and otherwise a temp PDF
    flattened into display order, cached per model state so repeated tool runs
    reuse it. Same page-for-page result as PdfTab.save_to().
    """
    model = getattr(AppState.get(), "page_model", None)
    if model is None or not base_path:
        return base_path
    with _SNAPSHOT_LOCK:
        if base_path in _SNAPSHOT_PATHS or base_path in _RETIRED_SNAPSHOTS:
            return base_path   # already flattened — never apply the model twice
    if not model.order:
        raise ValueError(tr("Die aktuelle Seitenansicht enthält keine Seiten."))
    try:
        sig = _model_signature(model, base_path)
    except Exception as exc:
        # Falling back to the file here discards edits visible in the manager.
        raise RuntimeError(tr(
            "Die aktuelle Seitenansicht konnte nicht vorbereitet werden: {p0}")
            .format(p0=exc)) from exc
    cached = _VIEW_SNAPSHOTS.get(sig)
    if cached and os.path.isfile(cached):
        return cached
    out = None
    try:
        from pypdf import PdfReader, PdfWriter
        n_file = len(PdfReader(base_path, strict=False).pages)
        # Identity view — the file already *is* what the user sees.
        if (not any(model.rotations.values()) and not model.foreign_src
                and [model.src.get(u) for u in model.order] == list(range(n_file))):
            return base_path
        writer = PdfWriter()
        sources = []
        rotations = []
        for uid in model.order:
            src_path, orig = model.page_source(uid, base_path)
            sources.append((src_path, orig))
            rotations.append(model.get_rotation(uid))
        write_view_pages(writer, sources, rotations, require_all=True)
        tmp_dir = snapshot_dir()
        from tools.temp_ownership import check_private_dir, owned_prefix
        check_private_dir(tmp_dir, create=True)
        fd, out = tempfile.mkstemp(prefix=owned_prefix("view"), suffix=".pdf", dir=tmp_dir)
        with os.fdopen(fd, "wb") as f:
            writer.write(f)
        # A file changed during assembly can otherwise leave a mixed or stale
        # view cached under the revision that existed when writing began.
        if _model_signature(model, base_path) != sig:
            raise RuntimeError(tr(
                "Eine Quelldatei wurde während der Vorbereitung geändert."))
    except Exception as exc:
        if out is not None:
            try:
                os.remove(out)
            except FileNotFoundError:
                pass
            except OSError:
                logging.debug("could not remove incomplete view snapshot %s", out,
                              exc_info=True)
        raise RuntimeError(tr(
            "Die aktuelle Seitenansicht konnte nicht vorbereitet werden: {p0}")
            .format(p0=exc)) from exc
    # Drop the previous snapshot of the same file — one temp file per document,
    # not one per edit.
    discard_snapshots_for(base_path)
    _remember_snapshot(sig, out)
    return out


class ToolScrollArea(QScrollArea):
    """QScrollArea that never auto-scrolls when a child widget receives focus.

    Qt's default QScrollArea installs an event filter on every child widget
    and calls ensureWidgetVisible() on FocusIn events.  This causes section
    labels that sit just above a button to be half-cropped at the top of the
    viewport the moment that button gets focus.  Intercepting FocusIn before
    the base-class eventFilter runs prevents that behaviour entirely.
    """
    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.FocusIn:
            return False   # don't let focus trigger ensureWidgetVisible
        return super().eventFilter(obj, event)


def make_label(text: str, dim=False, bold=False) -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    if dim:
        lbl.setObjectName("dimLabel")
    if bold:
        f = lbl.font(); f.setBold(True); lbl.setFont(f)
    return lbl


def make_separator() -> QFrame:
    sep = QFrame()
    sep.setObjectName("separator")
    sep.setFrameShape(QFrame.Shape.HLine)
    return sep


def _describe_os_error(exc):
    """A file-system failure in the words of someone trying to save a file.

    The path matters more than the errno: "cannot write here" is only useful
    if it says where here is.
    """
    path = getattr(exc, "filename", None) or ""
    reason = getattr(exc, "strerror", None) or str(exc)
    if path:
        return tr('Die Datei konnte nicht geschrieben werden:\n{p0}\n\n{p1}').format(
            p0=path, p1=reason)
    return tr('Die Datei konnte nicht geschrieben werden:\n{p0}').format(p0=reason)


class FileDropList(QListWidget):
    def __init__(self, extensions=("*.pdf",), parent=None):
        super().__init__(parent)
        self.extensions = [e.replace("*", "").lower() for e in extensions]
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setMinimumHeight(100)

    def dragEnterEvent(self, e):
        # Internes Umsortieren
        if e.source() is self:
            e.acceptProposedAction()
        # Externe Dateien vom Dateimanager
        elif e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        if e.source() is self:
            e.acceptProposedAction()
        elif e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        # Internes Drag & Drop — Qt übernimmt das Umsortieren
        if e.source() is self:
            super().dropEvent(e)
            return
        # Externe Dateien hinzufügen
        for url in e.mimeData().urls():
            path = url.toLocalFile()
            ext  = os.path.splitext(path)[1].lower()
            if any(ext == x for x in self.extensions):
                self._add_one(path)
        e.acceptProposedAction()

    def _add_one(self, path):
        item = QListWidgetItem("  " + os.path.basename(path))
        item.setData(Qt.ItemDataRole.UserRole, path)
        self.addItem(item)

    def add_files(self, paths):
        for p in paths: self._add_one(p)

    def get_paths(self):
        return [self.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.count())]

    def remove_selected(self):
        for item in self.selectedItems(): self.takeItem(self.row(item))

    def move_up(self):
        r = self.currentRow()
        if r > 0:
            item = self.takeItem(r); self.insertItem(r-1, item); self.setCurrentRow(r-1)

    def move_down(self):
        r = self.currentRow()
        if r < self.count()-1:
            item = self.takeItem(r); self.insertItem(r+1, item); self.setCurrentRow(r+1)


class LogBox(QPlainTextEdit):
    def __init__(self, placeholder="Log...", parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setMaximumHeight(110)
        self.setMinimumHeight(50)
        self.setPlaceholderText(placeholder)

    def log(self, msg: str, error=False):
        self.appendPlainText(("ERR  " if error else "OK   ") + msg)
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def clear_log(self): self.clear()


class BasePanel(QWidget):
    OPTIONS_WIDTH = 400
    TITLE    = "Tool"
    SUBTITLE = ""
    # Beschriftung des Ausführen-Buttons (pro Tool überschreibbar)
    RUN_LABEL = "  Ausführen"

    back_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._setup()

    def _setup(self):
        """Options in a slim column; the page stays the ordinary viewer.

        A tool used to be its own page and replace the document. Most of them
        are a short form, and covering the page to show it meant the operator
        could not see the file they were about to change. The column is the
        same one Crop/Scale and Booklet use for their settings. Those
        draw the sheet they are about to produce, and Graustufen still
        draws its own grid — that picture is the tool, not the source page.
        Everything else is just this column.
        """
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        scroll = self.build_tool_sidebar(subtitle=True, beside_viewer=True)
        outer.addWidget(scroll)
        # The scroll's own limits do not travel up to this widget, and a
        # parent that only sees the form's size hint hands the column the
        # whole window. Cap the panel itself.
        self.setMinimumWidth(scroll.minimumWidth())
        self.setMaximumWidth(scroll.maximumWidth())
        _register_themed(self)
        self._apply_theme()

    def _apply_theme(self):
        """Style the options column and, when present, the preview frame."""
        if not getattr(self, "_beside_viewer", False):
            return
        t = _TV
        bg = t["panel_bg"]
        splitter = getattr(self, "_tool_splitter", None)
        edge = f"border-right:1px solid {t['divider']};" if splitter is None else ""
        self._tool_left_w.setStyleSheet(
            f"QWidget#toolLeftPanel{{background:{bg};}}")
        self._tool_scroll.setStyleSheet(
            f"QScrollArea{{background:{bg};border:none;{edge}}}")
        # The log and the run button sit under the scrolling options, so a
        # long form (the preflight report) cannot push them off the window.
        self._tool_footer.setStyleSheet(
            f"QWidget#toolColumnFooter{{background:{bg};{edge}}}")
        self._tool_header.setStyleSheet(
            f"QWidget#toolColumnHeader{{background:{bg};{edge}}}")
        if splitter is not None:
            splitter.setStyleSheet(
                f"QSplitter::handle{{background:{t['splitter']};}}")
            self.apply_split_view_theme()

    def setup_split_view(self) -> QWidget:
        """Build the same options column beside a tool-owned preview."""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._tool_splitter = splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(4)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self.build_tool_sidebar(beside_viewer=True))
        right = self.build_tool_right_panel()
        splitter.addWidget(right)
        # Give extra width to the preview and keep the starting column width
        # consistent with form tools. The split can still be resized by hand.
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([self.OPTIONS_WIDTH, 10_000])
        outer.addWidget(splitter, 1)
        _register_themed(self)
        return right

    def build_tool_sidebar(self, *, subtitle=False, beside_viewer=False) -> QWidget:
        """The options column shared by every tool.

        Built-in tools pin the same log and action row beside both types of
        preview. The scroll-only form remains available to plugin panels
        building their own layout. Enter runs the visible tool from the
        options or preview, while arrow keys still navigate the preview.

        Sets self.log / self.run_btn. Kept vertically compact
        so the whole column fits without scrolling on typical screens.
        """
        # Read by build_action_row, which runs before this function returns.
        self._beside_viewer = beside_viewer
        panel = QWidget()
        panel.setObjectName("toolLeftPanel")
        panel.setStyleSheet(f"QWidget#toolLeftPanel{{background:{theme_color('PANEL')};}}")
        self._tool_left_w = panel   # exposed for panels that re-theme dynamically

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(12, 10, 12, 10); lay.setSpacing(6)

        self.back_btn = QPushButton("←")
        self.back_btn.setObjectName("backBtn")
        self.back_btn.setFixedSize(30, 28)
        self.back_btn.setAccessibleName(tr("Zurück zu den Werkzeugen"))
        self.back_btn.setToolTip(tr("Zurück zu den Werkzeugen"))
        self.back_btn.clicked.connect(self.back_requested)
        self.back_btn.hide()
        title = QLabel(tr(self.TITLE))
        title.setWordWrap(True)
        tf = title.font(); tf.setPointSize(13); tf.setBold(True); title.setFont(tf)
        heading = QHBoxLayout()
        heading.setSpacing(6)
        heading.addWidget(self.back_btn)
        heading.addWidget(title, 1)
        if beside_viewer:
            # Outside the scroll area: the way back must not scroll off.
            header = QWidget()
            header.setObjectName("toolColumnHeader")
            self._tool_header = header
            head_lay = QVBoxLayout(header)
            head_lay.setContentsMargins(12, 10, 12, 0)
            head_lay.setSpacing(6)
            head_lay.addLayout(heading)
            head_lay.addWidget(make_separator())
            lay.setContentsMargins(12, 6, 12, 10)
        else:
            lay.addLayout(heading)
        if subtitle and self.SUBTITLE:
            lay.addWidget(make_label(tr(self.SUBTITLE), dim=True))
        if not beside_viewer:
            lay.addWidget(make_separator())

        self.build_ui(lay)

        # Let combo boxes shrink with the sidebar instead of demanding their
        # widest item's full width (which used to blow the sidebar past its cap
        # and clip the right-hand side of the controls).
        for combo in panel.findChildren(QComboBox):
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(8)

        if beside_viewer:
            # These rows were written for a full-page form: a 220px label beside
            # the field. In the 400px column the other tools already use, that
            # label left the field about 120px and the column had to grow to
            # 460 before anything fitted. A shorter label wraps the long lines
            # and the field takes the rest, so this column can be the same width.
            for gb in panel.findChildren(QGroupBox):
                gb.setSizePolicy(QSizePolicy.Policy.Expanding,
                                 gb.sizePolicy().verticalPolicy())
            for lbl in panel.findChildren(QLabel):
                if (lbl.objectName() == "dimLabel"
                        and lbl.minimumWidth() == lbl.maximumWidth()
                        and lbl.minimumWidth() >= 180):
                    lbl.setFixedWidth(120)
            for combo in panel.findChildren(QComboBox):
                combo.setSizePolicy(QSizePolicy.Policy.Expanding,
                                    combo.sizePolicy().verticalPolicy())

        self.log = LogBox(tr("Log..."))
        self.log.setMaximumHeight(80)   # compact in the sidebar
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        self.build_action_row(btn_row)

        scroll = ToolScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # AsNeeded is a safety net: if a tool's controls are still wider than the
        # sidebar, they stay reachable via a scrollbar instead of being clipped.
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setStyleSheet(f"QScrollArea{{background:{theme_color('PANEL')};border:none;}}")
        scroll.setMinimumWidth(340); scroll.setMaximumWidth(480)
        self._tool_scroll = scroll

        if not beside_viewer:
            # Keep the original scroll-only widget for plugin layouts.
            lay.addStretch()
            lay.addWidget(make_separator())
            lay.addWidget(self.log)
            lay.addLayout(btn_row)
            scroll.setWidget(panel)
            return scroll

        # Beside the viewer the column is the whole tool, and a few of them
        # (preflight, the form list) are taller than the screen. The run
        # button used to scroll away with the options. It stays put now.
        lay.addStretch()
        scroll.setWidget(panel)
        host = QWidget()
        host.setObjectName("toolColumnHost")
        hl = QVBoxLayout(host)
        hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(0)
        hl.addWidget(header)
        hl.addWidget(scroll, 1)
        footer = QWidget()
        footer.setObjectName("toolColumnFooter")
        self._tool_footer = footer
        fl = QVBoxLayout(footer)
        fl.setContentsMargins(12, 4, 12, 10); fl.setSpacing(6)
        fl.addWidget(make_separator())
        fl.addWidget(self.log)
        fl.addLayout(btn_row)
        hl.addWidget(footer)
        host.setMinimumWidth(scroll.minimumWidth())
        host.setMaximumWidth(scroll.maximumWidth())
        return host

    def show_back_button(self):
        """For a tool opened from the list, which its column has replaced."""
        button = getattr(self, "back_btn", None)    # a plugin may build its own
        if button is not None:
            button.show()

    def build_tool_right_panel(self) -> QWidget:
        """The right half of a split-view tool (Crop/Scale, Booklet, Grayscale): a
        themed, empty container to build the preview into. Companion to
        build_tool_sidebar() above for the left half — three panels used to
        build this by hand, six identical lines each, and because those lines
        set the object name apply_split_view_theme() below styles, the two had
        drifted out of step in one of them before this was factored out.

        Returns the empty widget; add the tool's own preview into its layout
        (already a zero-margin QVBoxLayout). Sets self._tool_right_w, which
        apply_split_view_theme() reads.
        """
        right_w = QWidget()
        right_w.setObjectName("toolRightPanel")
        self._tool_right_w = right_w
        right_l = QVBoxLayout(right_w)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(0)
        return right_w

    def apply_split_view_theme(self):
        """The two stylesheet lines every split-view tool's _apply_theme()
        needs for build_tool_sidebar()'s and build_tool_right_panel()'s
        widgets. Call this first and add whatever else the tool's own
        right-pane content needs (a preview's background, a splitter handle,
        a status bar) after it — this only knows about the two containers."""
        t = _TV
        self._tool_left_w.setStyleSheet(
            f"QWidget#toolLeftPanel{{background:{t['panel_bg']};}}")
        self._tool_right_w.setStyleSheet(
            f"QWidget#toolRightPanel{{background:{t['viewer_bg']};}}")

    # ── Override ──────────────────────────────────────────────────────────────

    def build_ui(self, layout: QVBoxLayout):
        pass

    def add_stop_button(self, row: QHBoxLayout):
        """Put the Stop button in `row`. Hidden until something is running.

        Separate from build_action_row because two panels build their own
        action row — one to rename the button, one because its actions live
        inside its group boxes — and a tool that can start work it cannot stop
        is the thing this exists to prevent. Overriding build_action_row
        without calling this is caught by a test.
        """
        self.stop_btn = QPushButton(tr("Stopp"))
        self.stop_btn.setObjectName("secondaryBtn")
        self.stop_btn.setMinimumWidth(90)
        self.stop_btn.setVisible(False)
        self.stop_btn.clicked.connect(self.stop_running)
        row.addWidget(self.stop_btn)
        return self.stop_btn

    def build_action_row(self, row: QHBoxLayout):
        row.addStretch()
        # A tool that has taken a wrong turn — the wrong file, the wrong
        # settings, or simply longer than the person at the counter has — used
        # to leave no way out but killing the window, which loses every other
        # tab with it.
        self.add_stop_button(row)

        self.run_btn = QPushButton(tr(self.RUN_LABEL))
        self.run_btn.setObjectName("actionBtn")
        self.run_btn.setMinimumWidth(120)
        self.run_btn.clicked.connect(self._safe_run)
        row.addWidget(self.run_btn)

        from PyQt6.QtGui import QKeySequence, QShortcut
        # Opening a column tool focuses the shared page preview. Enter must
        # still run the visible tool there, rather than turn a source page.
        # Qt deactivates these shortcuts when the panel is hidden or another
        # window/dialog owns focus, preserving normal viewer and modal keys.
        sc = QShortcut(QKeySequence(Qt.Key.Key_Return), self)
        sc.setContext(Qt.ShortcutContext.WindowShortcut)
        sc.setAutoRepeat(False)
        sc.activated.connect(self._enter_pressed)
        sc2 = QShortcut(QKeySequence(Qt.Key.Key_Enter), self)
        sc2.setContext(Qt.ShortcutContext.WindowShortcut)
        sc2.setAutoRepeat(False)
        sc2.activated.connect(self._enter_pressed)

    def _run_action(self) -> str:
        raise NotImplementedError

    def _enter_pressed(self):
        """Enter-Taste führt immer das Tool aus. (Checkboxen toggelt man mit der
        Leertaste — Enter eine Einstellung ändern zu lassen war verwirrend.)"""
        # An edited spin box has not emitted its value yet when Enter is taken
        # by the window shortcut instead of the editor. Commit its text first,
        # or the tool runs with the previous value.
        focus = QApplication.focusWidget()
        if isinstance(focus, QLineEdit):
            focus = focus.parentWidget()
        if isinstance(focus, QAbstractSpinBox):
            focus.interpretText()
        # Keyboard execution obeys the same busy/availability gate as a click.
        if self.run_btn.isEnabled():
            self.run_btn.click()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def current_pdf(self) -> str:
        """Pfad der PDF, die das Tool verarbeiten soll — die Seiten so, wie der
        Viewer sie zeigt (Reihenfolge, Drehung, eingefügte Seiten). Für den
        Original-Dateinamen (Titelzeile, Ausgabename) AppState.current_pdf.

        Use this for processing and for previews that inspect a flattened PDF.
        A preview can instead resolve each displayed position through PageModel
        to its source page and rotation (as Crop/Scale does to reuse the viewer's
        render cache). Reading AppState's path without that mapping measures
        and previews the file on disk, so a rotated page comes out in its
        original orientation."""
        return ensure_view_snapshot(AppState.get().current_pdf)

    def require_pdf(self) -> str:
        """Gibt aktuellen PDF-Pfad zurück, wirft Fehler wenn keine offen."""
        path = AppState.get().current_pdf
        if not path:
            raise ValueError(tr(
                "Keine PDF geöffnet.\n"
                "Öffne zuerst eine PDF im Page Viewer (linke Seite)."))
        if not os.path.isfile(path):
            # A document *is* open — its file has gone from under it. Saying
            # "no PDF open" here sent the operator to open the file they
            # already had open, which is the one thing that cannot work; a
            # stick pulled out, a share dropped or a file moved by someone
            # else all arrived as that same wrong sentence.
            raise ValueError(tr(
                "Die Datei ist nicht mehr auffindbar:\n{p0}\n\n"
                "Sie wurde verschoben, umbenannt oder geloescht — oder das "
                "Laufwerk ist nicht mehr verbunden. Die Seitenansicht zeigt "
                "noch den letzten Stand; zum Weiterarbeiten die Datei wieder "
                "verfuegbar machen und neu oeffnen."
            ).format(p0=path))
        # Central guard: a locked PDF cannot be processed and otherwise surfaces
        # as a cryptic library error (PasswordError / FileNotDecryptedError /
        # PdfiumError) in each tool. Give one clear message instead.
        #
        # Locked, not merely encrypted. This used to test is_encrypted, which is
        # true of every restricted file as well — an owner password with no user
        # password — and those read perfectly. The tools were refusing documents
        # that pikepdf and pdfium open without being asked for anything.
        if is_locked(path):
            raise ValueError(tr(
                "Diese PDF ist passwortgeschützt.\n"
                "Bitte zuerst entsperren (Passwort entfernen), dann erneut öffnen."))
        # And a document with no pages in it, which every tool then failed at in
        # its own way — "Accessing nonexistent PDF page number" from one,
        # "Failed to load document (PDFium: Success)" from another.
        try:
            import pikepdf
            with pikepdf.open(path) as _pdf:
                empty = len(_pdf.pages) == 0
        except Exception:
            empty = False      # unreadable for another reason: let the tool say so
        if empty:
            raise ValueError(tr("Das PDF enthaelt keine Seiten."))
        # Only now flatten the page manager's view: the guards above have to run
        # on the real file (an encrypted one can't be copied page by page).
        return ensure_view_snapshot(path)

    def open_result(self, path: str, title: str = ""):
        """Öffnet ein Ergebnis in einem neuen Tab."""
        AppState.get().open_result(path, title)

    def _safe_run(self):
        self.log.clear_log()
        if hasattr(self, "run_btn"):
            self.run_btn.setEnabled(False)
        QApplication.processEvents()
        try:
            msg = self._run_action()
            if msg is not None:
                self.log.log(msg or "Fertig.")
        except (ValueError, RuntimeError) as e:
            # Intentional, user-facing errors (no PDF, encrypted, bad input …):
            # show just the message, not a scary traceback.
            self.log.log(str(e), error=True)
        except OSError as e:
            # A read-only stick, a full disk, a folder that is no longer there.
            # None of those is a bug in this application and none of them is
            # helped by a traceback — but eight of the thirteen tools printed
            # one, because "cannot write the file" arrived here as an
            # unexpected exception like any other.
            self.log.log(_describe_os_error(e), error=True)
            logging.debug("tool could not write its output", exc_info=True)
        except Exception as e:
            # Unexpected error = likely a bug: keep the traceback for diagnosis.
            self.log.log(str(e), error=True)
            self.log.log(traceback.format_exc(), error=True)
        finally:
            # Skip re-enabling if the action manages the button itself (e.g. async OCR)
            if hasattr(self, "run_btn") and not getattr(self, "_async_running", False):
                self.run_btn.setEnabled(True)

    def run_async(self, work_fn, on_done, *, on_error=None,
                  on_progress=None, busy_label=None, source_paths=()):
        """Run heavy work off the UI thread so the window stays responsive.

        ``work_fn(report)`` executes on a worker thread. ``report`` is a
        :class:`tools.jobs.Progress`: call it to post a progress line, and use
        ``report.check()`` / ``report.run(cmd)`` so the work can be stopped.
        It must touch only plain data, never Qt widgets. When it returns,
        ``on_done(result)`` runs back on the GUI thread; failures go to
        ``on_error(exc)`` (default: log the error). The run button is disabled
        for the duration (optionally relabelled to ``busy_label``), a Stop
        button appears beside it, and both are restored afterwards. Call this
        from _run_action and ``return None``. List input PDF paths in
        ``source_paths`` so cached view snapshots remain available to the job.
        """
        if getattr(self, "_async_running", False):
            raise RuntimeError(tr("Vorgang läuft bereits — bitte warten."))

        token = object()
        self._async_token = token
        self._async_running = True
        prev_label = None
        if hasattr(self, "run_btn"):
            self.run_btn.setEnabled(False)
            if busy_label:
                prev_label = self.run_btn.text()
                self.run_btn.setText(tr(busy_label))
        if hasattr(self, "stop_btn"):
            self.stop_btn.setEnabled(True)
            self.stop_btn.setVisible(True)
        self._busy_changed(True)

        restored = False
        job = None

        def _restore():
            nonlocal restored
            # done/error and finished are separate queued signals. A done
            # callback may start a new job before the old finished arrives.
            if restored or sip.isdeleted(self) or self._async_token is not token:
                return
            restored = True
            self._async_running = False
            self._busy_changed(False)
            if hasattr(self, "run_btn"):
                self.run_btn.setEnabled(True)
                if prev_label is not None:
                    self.run_btn.setText(prev_label)
            if hasattr(self, "stop_btn"):
                self.stop_btn.setVisible(False)
            # Confirmation belongs here, not on the error path: a cancelled job
            # deliberately emits no error — stopping is not a failure — so the
            # only place that reliably runs after a stop is `finished`. Without
            # this the log ended on "Wird abgebrochen …" and never said it had.
            if job is not None and job.cancelled:
                # Stop can arrive after the final cancellation check and after
                # a file has been published, so its existence is not known here.
                self.log.log(tr("Abgebrochen. Bitte prüfen, ob eine Ausgabedatei erstellt wurde."))

        def _progress(msg):
            if not sip.isdeleted(self) and self._async_token is token and not restored:
                (on_progress or self.log.log)(msg)

        def _done(result):
            if sip.isdeleted(self) or self._async_token is not token or restored:
                return
            _restore()
            on_done(result)

        def _error(exc):
            if sip.isdeleted(self) or self._async_token is not token or restored:
                return
            _restore()
            if on_error:
                on_error(exc)
            else:
                self.log.log(str(exc), error=True)

        # A pool job, not a QThread. The panel keeps a handle so it can tell
        # whether work is still running and cancel it, but the job's lifetime no
        # longer depends on that reference: tools/jobs.py owns it until run()
        # has returned. _restore is also hung off `finished`, so a cancelled job
        # still gives the button back.
        from tools.jobs import Progress, submit
        leases = ((), ())
        try:
            leases = _lease_source_paths(source_paths)
            job = submit(
                lambda job: work_fn(Progress(job)),
                owner=self, name=type(self).__name__,
                on_progress=_progress, on_done=_done, on_error=_error,
                on_finished=_restore,
                on_cleanup=lambda: _release_source_paths(leases))
        except Exception:
            _release_source_paths(leases)
            _restore()
            raise
        self._async_job = job

    def _busy_changed(self, busy):
        """A job started or ended, for controls that must not change meanwhile."""

    def stop_running(self):
        """Stop whatever this panel started. Safe to call when nothing is."""
        job = getattr(self, "_async_job", None)
        if job is None or job.is_finished:
            return False
        job.cancel()
        if hasattr(self, "stop_btn"):
            # Left visible but dead: the work stops at its next checkpoint,
            # which on a Ghostscript run is immediate and on a page loop is
            # the end of the current page. A button that vanished here would
            # read as "already stopped" while the log was still moving.
            self.stop_btn.setEnabled(False)
        self.log.log(tr("Wird abgebrochen …"))
        return True

    def save_pdf(self, caption="PDF speichern als") -> str:
        src = AppState.get().current_pdf
        stem = os.path.splitext(os.path.basename(src))[0] if src else "output"
        slug = caption.lower()
        for ch in " äöüßàáâãèéêëìíîïòóôõùúûü./\\:()→":
            slug = slug.replace(ch, "_")
        slug = slug.strip("_")[:30]
        tmp_dir = os.path.join(tempfile.gettempdir(), "folio_output")
        os.makedirs(tmp_dir, exist_ok=True)
        return os.path.join(tmp_dir, f"{stem}_{slug}_{uuid.uuid4().hex[:6]}.pdf")

    def save_dir(self) -> str:
        src = AppState.get().current_pdf
        stem = os.path.splitext(os.path.basename(src))[0] if src else "output"
        tmp_dir = os.path.join(tempfile.gettempdir(), "folio_output", f"{stem}_{uuid.uuid4().hex[:6]}")
        os.makedirs(tmp_dir, exist_ok=True)
        return tmp_dir

    def pick_pdf(self, caption="PDF öffnen") -> str:
        path, _ = QFileDialog.getOpenFileName(self, tr(caption), "", tr("PDF Dateien (*.pdf)"))
        return path or ""

    def pick_pdfs(self) -> list:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("PDFs öffnen"), "", tr("PDF Dateien (*.pdf)"))
        return paths

    def pick_images(self) -> list:
        # Same image list the rest of the app accepts, so this dialog cannot
        # hide a format the converter handles (it was missing *.gif).
        from tools.multi_open import IMAGE_EXTS
        pattern = " ".join("*" + e for e in sorted(IMAGE_EXTS))
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("Bilder öffnen"), "", tr("Bilder") + f" ({pattern})")
        return paths
