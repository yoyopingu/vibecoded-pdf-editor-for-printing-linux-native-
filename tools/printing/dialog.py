"""
The print dialog: what to print, on what, and how.

Paper size, orientation, duplex, colour mode, page ranges, copies and
collation, resolved against what the printer says it can do. The sending
itself is tools/printing/spool.py; this decides what to ask it for.
"""
import os, logging
from dataclasses import replace
from PyQt6.QtWidgets import (QButtonGroup, QWidget, QVBoxLayout, QHBoxLayout,
                             QPushButton, QTabBar, QSizePolicy,
                             QLabel, QFrame, QApplication, QScrollArea, QDialog,
                             QSpinBox, QLineEdit, QCheckBox, QGroupBox, QProgressBar)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer, QSize, QRectF, QSizeF
from PyQt6.QtGui import (QPageLayout, QPixmap, QPainter, QPen, QColor,
                         QIcon, QPainterPath)
from tools.i18n import tr
from tools.printing.preview import _PrintPreview
from tools.printing.progress import PageProgress, page_update
from tools.render.images import pil_to_qpixmap
from tools.printing import prefs
from tools.printing.content import (
    DOCUMENT, DOCUMENT_AND_MARKUPS, DOCUMENT_AND_STAMPS, FORM_FIELDS_ONLY,
    PrintContentError)
from tools.printing.spool import (PAPER_PRINTER_DEFAULT,
                                  _run_capturing, paper_size_pt, print_via_gs,
                                  prerender_for_qt, paper_sources, queue_defaults)
from tools.viewer.model import _positions_to_str
from tools.viewer.tab_base import owning_tab
from tools.theme import _TV


_ORIENT_ICONS = {}


def _orient_icon(kind, on):
    """20×18 stroke icon for auto / portrait / landscape, concept `.orient`."""
    key = (kind, bool(on), _TV["acc"], _TV["dim"])
    cached = _ORIENT_ICONS.get(key)
    if cached is not None:
        return cached
    pm = QPixmap(20, 18)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    color = QColor(_TV["acc"] if on else _TV["dim"])
    pen = QPen(color, 1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    if kind == 1:       # Hochformat
        p.drawRoundedRect(QRectF(6, 2, 8, 14), 1.2, 1.2)
    elif kind == 2:     # Querformat
        p.drawRoundedRect(QRectF(2, 5, 16, 9), 1.2, 1.2)
    else:               # Automatisch: page + two rotate ticks
        p.drawRoundedRect(QRectF(6, 3, 8, 11), 1.0, 1.0)
        left = QPainterPath()
        left.moveTo(3, 8)
        left.quadTo(3, 3, 6, 3)
        p.drawPath(left)
        p.drawLine(3, 5, 3, 8)
        p.drawLine(3, 8, 6, 8)
        right = QPainterPath()
        right.moveTo(17, 10)
        right.quadTo(17, 15, 14, 15)
        p.drawPath(right)
        p.drawLine(17, 13, 17, 10)
        p.drawLine(17, 10, 14, 10)
    p.end()
    icon = QIcon(pm)
    _ORIENT_ICONS[key] = icon
    return icon


def _qt_page_sizes():
    """The paper names this dialog uses, as Qt's page-size ids.

    One table, read in both directions — the reverse of it is what turns the
    queue's default back into a name for the combo. It used to be written out
    twice, once each way, and the lp->Qt copy spelled the ids `QPrinter.PageSize`,
    which is PyQt5: PyQt6 moved them to QPageSize.PageSizeId. That copy was only
    reached when Ghostscript had already failed, so it sat there raising
    AttributeError for anyone who got that far.
    """
    from PyQt6.QtGui import QPageSize
    ids = QPageSize.PageSizeId
    return {"A4": ids.A4, "A3": ids.A3, "A5": ids.A5, "Letter": ids.Letter,
            "Legal": ids.Legal, "B4": ids.B4, "B5": ids.B5,
            "Executive": ids.Executive, "Folio": ids.Folio}


def _is_gone(obj):
    """Has Qt already destroyed this widget's C++ half?

    deleteLater() frees that half while the Python object it was wrapped in
    lives on, so a weakref still hands back something that looks like a
    dialog and is not one. Touching it — emitting one of its signals from a
    worker that has just finished — does not raise RuntimeError, it takes the
    process down. This is the check that has to happen first, and it is why
    the font check crashed the print tests seven runs in eight: the only tests
    that waited long enough for Ghostscript to finish were also the ones that
    then closed the dialog.
    """
    try:
        from PyQt6 import sip
    except ImportError:      # not available in this build; the weakref is all
        return False         # there is, and RuntimeError has to do the rest
    try:
        return sip.isdeleted(obj)
    except Exception:
        return False


_QUEUE_INFO_CACHE = {}       # printer -> {"sources": ..., "defaults": ...}
_LOADING_PRINTER_DEFAULTS = "Drucker-Standardeinstellungen werden geladen…"

# Not a CUPS queue. Acrobat's "Adobe PDF": it sits in the printer list, and
# Drucken writes the job to a PDF file instead of sending it to lp.
PDF_PRINTER = "copyshop-pdf"
_PRINTER_LIST_CACHE = None   # (names:list[str], default:str) — last enumeration seen.
                             # Only ever a head start: every dialog open
                             # re-enumerates and replaces it if it has changed.


class _SettingsScroll(QScrollArea):
    """The dialog's settings pane, minus the mouse wheel.

    Scrolling the pane slid the controls out from under the cursor while
    the operator was reaching for the preview, where the wheel now walks
    the pages instead. The scrollbars stay: on a short screen the pane's
    content is taller than the viewport, and the last row is reached by
    dragging one — which is what _content_height() keeps possible by
    raising the pane's minimum to its size hint.
    """

    def wheelEvent(self, e):
        e.accept()   # handled by doing nothing: the pane stays put


class _HandlingTabs(QTabBar):
    """The Größe / Poster / Mehrere / Broschüre strip, minus the wheel.

    QTabBar changes the current tab on a wheel event on its own, so the
    gesture switched handling modes while the operator was reaching for
    the preview — the pane's own _SettingsScroll never even saw the
    event, because the tab bar consumed it first. The tabs stay clickable;
    only the wheel is taken away.
    """

    def wheelEvent(self, e):
        e.accept()   # handled by doing nothing: the tab stays selected


class _JobReporter:
    def __init__(self, job, emit):
        import threading
        self._job = job
        self._emit = emit
        self._lock = threading.Lock()
        self._handoff = False

    def __call__(self, message):
        self._emit(message)

    @property
    def cancelled(self):
        return self._job.cancelled

    @property
    def handoff_started(self):
        with self._lock:
            return self._handoff

    def check(self):
        if self._job.cancelled:
            from tools.jobs import Cancelled
            raise Cancelled()

    def begin_handoff(self):
        from tools.jobs import Cancelled
        with self._lock:
            if self._job.cancelled:
                raise Cancelled()
            self._handoff = True

    def cancel(self):
        with self._lock:
            if self._handoff:
                return False
            self._job.cancel()
            return True


def _stage_raster_item(item, work):
    import tempfile
    pil, orient, width, height = item
    fd, path = tempfile.mkstemp(suffix="_print_page.png")
    os.close(fd)
    try:
        pil.save(path, "PNG", compress_level=1)
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    work.append(path)
    return path, orient, width, height


class _ProgressPopup(QDialog):
    """The print-progress popup, with Esc wired to the job's cancellation.

    A plain QDialog answers Esc by hiding itself — and the Abbrechen button
    lives inside this popup, so that gesture would remove the only way to
    stop the job and leave the disabled dialog behind with no way out. Esc
    therefore cancels, the same as the button, and the same as Esc on the
    main dialog, whose done() cancels the owned job.
    """

    def __init__(self, parent, on_cancel):
        super().__init__(parent)
        self._on_cancel = on_cancel

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self._on_cancel()
            return
        super().keyPressEvent(event)


class PrintDialog(QDialog):
    """
    Vollstaendiger Druckdialog mit allen gaengigen Optionen.
    Verwendet Qt QPrinter wenn verfuegbar, sonst Ghostscript/lp als Fallback.
    """

    def done(self, result_code):
        """Close down the background work this dialog started.

        Printer enumeration and the print job itself run on the pool. Closing
        the dialog used to leave them running against a widget on its way out;
        they now stop at their next checkpoint and their results are dropped.

        The percentage beside "Feste Größe" is a one-off for this job. It
        goes back to 100 % on the way out, so the next open does not inherit
        it — including when the dialog is closed without printing.
        """
        try:
            self._print_cancelled = True
            from tools.jobs import cancel_owner
            cancel_owner(self)
            preview = getattr(self, "_preview", None)
            if preview is not None and not _is_gone(preview):
                cancel_owner(preview)
        except Exception:
            logging.debug("print dialog: cancelling background jobs failed",
                          exc_info=True)
        pct = getattr(self, "scale_pct", None)
        if pct is not None and not _is_gone(pct):
            pct.setValue(100)
        super().done(result_code)

    # Delivers the async-enumerated printer list to the GUI thread.
    _printers_loaded = pyqtSignal(list, str)

    # (unembedded font names, whether the print path redraws the page
    # differently) — both worked out off the GUI thread.
    _fonts_checked  = pyqtSignal(list, bool)

    # Print-job results delivered from the worker thread to the GUI thread.
    # (A background thread has no event loop, so QTimer.singleShot never fires
    # there — signals are auto-queued to the GUI thread instead.)
    _print_status   = pyqtSignal(object)
    # pages, copies, skipped (dropped from the sent file), dropped (pages an
    # imposed job could never include — they are not in the page count)
    _print_finished = pyqtSignal(object, int, object, object)
    _print_failed   = pyqtSignal(str)
    _print_qt_send  = pyqtSignal(object)                # packed args tuple

    # Exact paper dimensions in points (portrait baseline, ISO 216)

    def __init__(self, pdf_path, model, parent=None):
        super().__init__(parent, Qt.WindowType.Dialog)
        self.pdf_path = pdf_path
        self.model    = model
        self._progress = None       # transfer-progress popup while a job spools
        self._print_cancelled = False  # Abbrechen was pressed on the job
        self._print_job = None        # the running job, for the popup's Abbrechen
        self._print_reporter = None
        self._printing = False
        self._preview_ready = False
        name = os.path.basename(pdf_path) if pdf_path else ""
        self.setWindowTitle(
            tr("Drucken") if not name else tr("Drucken") + " — " + name)
        # A floor, not the size it opens at. 980px used to be the minimum, so
        # on a laptop whose logical screen is under that (1366 at 150%, a
        # 1280-wide panel, a 1024 netbook) the window simply hung off the
        # right edge. The preferred size is applied in _fit_on_screen, and
        # shrunk to whatever the screen can actually show.
        self.setMinimumSize(720, 480)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._setup()

    def showEvent(self, event):
        super().showEvent(event)
        # Two passes. The first runs as soon as we are on screen. The second
        # waits until the window manager has reported the real title-bar
        # height — on the first pass that height is often still zero, and
        # sizing the client to the whole screen then leaves Drucken below
        # the bottom edge.
        self._fit_pass = 0
        QTimer.singleShot(0, self._fit_on_screen)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_preview_width()

    def _frame_insets(self):
        """Pixels the window manager draws around the client area.

        A zero answer is not "there is no title bar". It is "the window
        manager has not said yet". Treating zero as zero is how the client
        was made as tall as the screen and the buttons fell off the bottom.
        """
        extra_w = extra_h = 0
        handle = self.windowHandle()
        if handle is not None:
            margins = handle.frameMargins()
            extra_w = margins.left() + margins.right()
            extra_h = margins.top() + margins.bottom()
        frame = self.frameGeometry()
        extra_w = max(extra_w, frame.width() - self.width())
        extra_h = max(extra_h, frame.height() - self.height())
        return max(extra_w, 12), max(extra_h, 56)

    def _content_height(self):
        """How tall the dialog has to be to show the last row and the buttons.

        Shorter than this, the scroll area used to squash the settings and
        slice the bottom border off with no scrollbar. The settings pane's
        minimum is raised to its hint so a short screen scrolls instead.
        """
        pane = getattr(self, "_settings_pane", None)
        bar = getattr(self, "_action_bar", None)
        if pane is None or bar is None or _is_gone(pane) or _is_gone(bar):
            return self.sizeHint().height()
        hint = pane.sizeHint().height()
        if hint > pane.minimumHeight():
            pane.setMinimumHeight(hint)
        return hint + bar.sizeHint().height() + 8

    def _fit_on_screen(self):
        """Keep the whole window, title bar included, inside the screen.

        Both edges. A dialog that is taller than the monitor does not clip
        politely inside itself — the bottom, buttons and all, is simply not
        on the desktop. Shrink to what is left after the frame, then slide
        back if we were parked past an edge.
        """
        if _is_gone(self) or not self.isVisible():
            return
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        extra_w, extra_h = self._frame_insets()
        room_w = max(520, avail.width() - extra_w)
        room_h = max(400, avail.height() - extra_h)
        if self.minimumWidth() > room_w:
            self.setMinimumWidth(room_w)
        if self.minimumHeight() > room_h:
            self.setMinimumHeight(room_h)
        need_h = self._content_height()
        w = min(max(self.width(), self.sizeHint().width(), 1000), room_w)
        h = min(max(need_h, self.sizeHint().height()), room_h)
        w = max(self.minimumWidth(), min(w, room_w))
        h = max(self.minimumHeight(), min(h, room_h))
        if w != self.width() or h != self.height():
            self.resize(w, h)
        frame = self.frameGeometry()
        # The insets above are a floor. If the real frame is taller than
        # that floor, the overflow is still off the desktop — give it back.
        over_w = max(0, frame.width() - avail.width())
        over_h = max(0, frame.height() - avail.height())
        if over_w or over_h:
            self.resize(max(self.minimumWidth(), self.width() - over_w),
                        max(self.minimumHeight(), self.height() - over_h))
            frame = self.frameGeometry()
        x, y = frame.x(), frame.y()
        if frame.left() < avail.left():
            x += avail.left() - frame.left()
        if frame.right() > avail.right():
            x -= frame.right() - avail.right()
        if frame.top() < avail.top():
            y += avail.top() - frame.top()
        if frame.bottom() > avail.bottom():
            y -= frame.bottom() - avail.bottom()
        x = max(avail.left(), min(x, avail.right() - max(1, frame.width()) + 1))
        y = max(avail.top(), min(y, avail.bottom() - max(1, frame.height()) + 1))
        if x != frame.x() or y != frame.y():
            self.move(x, y)
        self._fit_pass = getattr(self, "_fit_pass", 0) + 1
        if self._fit_pass == 1:
            QTimer.singleShot(50, self._fit_on_screen)

    def _fit_preview_width(self):
        """Give the settings column the width a narrow window took from it.

        The sheet is 316px when there is room. Below that it steps down so
        the printer row and the sheet-option grid are not pushed off the
        right of the dialog.
        """
        preview = getattr(self, "_preview", None)
        if preview is None or _is_gone(preview):
            return
        w = self.width()
        # 316 is the sheet the dialog was drawn around. Only give it up once
        # the window itself is too narrow to keep the settings on screen.
        if w >= 960:
            want = 316
        elif w >= 820:
            want = 260
        else:
            want = 210
        if preview.width() != want:
            preview.setFixedWidth(want)

    def _scale_buttons(self):
        """The three scaling modes, in the order the rest of the code numbers
        them: 0 fit, 1 fixed size, 2 shrink only."""
        return (self.scale_fit, self.scale_fixed, self.scale_shrink)

    def _scale_index(self):
        """Which mode is chosen, as the index spool.py expects."""
        checked = self._scale_group.checkedId()
        return checked if checked >= 0 else 0

    def _set_scale_index(self, index):
        if isinstance(index, int) and 0 <= index < 3:
            self._scale_buttons()[index].setChecked(True)

    def _sync_scale_pct(self):
        """The percentage only means anything beside "Feste Größe"."""
        on = self.scale_fixed.isChecked()
        self.scale_pct.setEnabled(on)

    @property
    def collate(self) -> bool:
        """True: 1,2,3,1,2,3 (sorted sets). False: 1,1,2,2,3,3 (grouped)."""
        return self._collate_sorted.isChecked()

    @property
    def orient_idx(self) -> int:
        """0 auto, 1 portrait, 2 landscape — what preview and spool already use."""
        i = self._orient_group.checkedId()
        return i if i >= 0 else 0

    def _set_orient_idx(self, index):
        if isinstance(index, int) and 0 <= index < 3:
            self._orient_btns[index].setChecked(True)
            self._sync_orient_icons()

    def _sync_orient_icons(self):
        if _is_gone(self):
            return
        on = self.orient_idx
        for i, btn in enumerate(self._orient_btns):
            if _is_gone(btn):
                return
            btn.setIcon(_orient_icon(i, i == on))

    def _on_handling_tab(self, idx):
        modes = ("size", "poster", "nup", "booklet")
        self.handling = modes[idx] if 0 <= idx < 4 else "size"
        for mode, pane in self._handling_panes.items():
            pane.setVisible(mode == self.handling)
        self._sync_preview()

    def _set_handling(self, mode):
        modes = ("size", "poster", "nup", "booklet")
        if mode not in modes:
            mode = "size"
        idx = modes.index(mode)
        if self._handling_bar.currentIndex() != idx:
            self._handling_bar.setCurrentIndex(idx)
        else:
            self.handling = mode
            for name, pane in self._handling_panes.items():
                pane.setVisible(name == mode)

    def _handling_opts(self):
        """Poster / n-up / booklet controls, as the preview composites them."""
        n = len(self.model.order)
        return {
            "tile_pct": self.poster_pct.value(),
            "overlap_mm": self.poster_overlap.value(),
            "cut_marks": self.poster_cutmarks.isChecked(),
            "labels": self.poster_labels.isChecked(),
            "count": self.nup_count.currentData() or 4,
            "order": self.nup_order.currentData() or "h",
            "border": self.nup_border.isChecked(),
            "nup_rotate": self.nup_rotate.isChecked(),
            "side": self.booklet_side.currentData() or "both",
            "bind": self.booklet_bind.currentData() or "left",
            "sheet_from": self.booklet_from.value(),
            "sheet_to": self.booklet_to.value(),
            "booklet_rotate": self.booklet_rotate.isChecked(),
            "page_count": n,
        }

    def _job_paper(self):
        """Media name sent with the job. Empty when the checkbox hands the
        paper to the printer, overriding whatever the combo has selected."""
        if self.by_page_size_check.isChecked():
            return ""
        return self.selected_paper()

    def _imposition_paper(self):
        """Resolvable stock for an imposed sheet, or "" when it is unknown."""
        key = self._job_paper()
        return key if paper_size_pt(key) is not None else ""

    def _validate_imposition_paper(self):
        if self.handling not in ("poster", "nup", "booklet"):
            return True
        if self._imposition_paper():
            return True
        self.status_lbl.setText(tr(
            "Poster, Mehrere und Broschüre benötigen ein bekanntes "
            "Papierformat. Bitte eine Papiergröße wählen und »Papier dem "
            "Drucker überlassen« deaktivieren."))
        return False

    def _selected_pages_text(self):
        """The pages picked in the page manager, as "1-3, 5" — or "" if none."""
        try:
            order = self.model.order
            positions = sorted(i + 1 for i, uid in enumerate(order)
                               if uid in self.model.selected)
            return _positions_to_str(positions)
        except Exception:
            logging.debug("print dialog: could not read the page selection",
                          exc_info=True)
            return ""

    def _setup(self):
        from PyQt6.QtWidgets import QGridLayout, QRadioButton, QComboBox

        # Solid themed background. Without this the dialog inherits the system
        # palette; on a light desktop the transparent settings pane then shows
        # light, and the (light) theme text/labels become invisible — the
        # "invisible hitboxes". Painting the panel colour keeps text readable
        # regardless of the OS theme.
        # Compact spins match concept `input[type=number]` (min-height 30).
        # The app sheet uses 36 px, which made the % box sit across two
        # scale radios.
        self.setStyleSheet(
            f"QDialog{{background:{_TV['panel_bg']};}}"
            f"QSpinBox{{min-height:30px;max-height:30px;padding-left:8px;}}")

        # ── Layout helpers ────────────────────────────────────────────────────
        def _flex(box, chars=14):
            """Let a combo shrink instead of forcing the dialog past the screen.

            The default policy sizes the box to its longest entry and then
            refuses to go narrower, which is what pushed the dpi box and the
            right-hand sheet options off a small monitor.
            """
            box.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(chars)

        def _flbl(text):
            """Field label: left-aligned, flush to the preview."""
            l = QLabel(text)
            l.setStyleSheet(
                f"color:{_TV['text']};background:transparent;font-size:13px;")
            l.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            l.setWordWrap(False)
            return l

        # ── Dialog layout: [ preview | divider | settings ] on top, a pinned
        #    action bar at the bottom that is ALWAYS visible (outside the scroll
        #    area, so the Print button never gets clipped on short screens).
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        root = QHBoxLayout()
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        outer.addLayout(root, 1)

        # Left: preview panel
        self._preview = _PrintPreview(self.pdf_path, self.model, self)
        root.addWidget(self._preview)

        # 1-px vertical divider — must use background, not color, for QFrame
        div = QFrame()
        div.setFrameShape(QFrame.Shape.VLine)
        div.setFixedWidth(1)
        div.setStyleSheet(
            f"QFrame{{background:{_TV['border']};border:none;}}")
        root.addWidget(div)

        # Right: scrollable settings (scrollbars only — see _SettingsScroll)
        scroll = _SettingsScroll()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # AsNeeded, not always off. The settings row is wider than a small
        # screen can give it; with the bar forced off, the right-hand controls
        # were clipped inside the window even after the window itself fitted.
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # Scope to QScrollArea — a bare "border:none;" here cascades to every
        # child widget and strips the comboboxes'/buttons' own borders, making
        # them look like plain text ("invisible" clickable controls).
        scroll.setStyleSheet("QScrollArea{background:transparent;border:none;}")
        root.addWidget(scroll, 1)

        right = QWidget()
        self._settings_pane = right
        right.setObjectName("printSettingsPane")
        # Scope to this widget only, so the transparent background does not
        # cascade onto the child controls.
        right.setStyleSheet(
            "QWidget#printSettingsPane{background:transparent;}")
        scroll.setWidget(right)
        rl = QVBoxLayout(right)
        # Concept `.settings`: padding 16px 18px 12px.
        rl.setContentsMargins(18, 16, 18, 12)
        rl.setSpacing(6)

        n = len(self.model.order)

        # Filename lives in the window title (`Drucken — datei.pdf`), not as a
        # heading in this pane — that is how the concept dialog is laid out.

        # ── Top field grid: Drucker / Kopien / Farbe ─────────────────────────
        # Left-aligned, flush to the preview — not right-aligned against the
        # controls. 128px is enough for these three words and still lines the
        # controls up; 176px left a hole that pushed Bitmap and dpi off a
        # small screen.
        fields = QGridLayout()
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setHorizontalSpacing(10)
        fields.setVerticalSpacing(8)
        fields.setColumnMinimumWidth(0, 128)
        fields.setColumnStretch(0, 0)
        fields.setColumnStretch(1, 1)
        for row in range(3):
            fields.setRowMinimumHeight(row, 32)

        fields.addWidget(_flbl(tr("Drucker")), 0, 0)
        printer_row = QHBoxLayout()
        printer_row.setContentsMargins(0, 0, 0, 0)
        printer_row.setSpacing(10)
        self.printer_combo = QComboBox()
        _flex(self.printer_combo, 10)
        self._hw_margin_mm = 3.0
        printer_row.addWidget(self.printer_combo, 1)
        self.bitmap_check = QCheckBox(tr("Als Bitmap"))
        printer_row.addWidget(self.bitmap_check)
        self.bitmap_dpi = QComboBox()
        for dpi in (150, 300, 600, 1200):
            self.bitmap_dpi.addItem(f"{dpi} dpi", dpi)
        self.bitmap_dpi.setCurrentIndex(1)          # 300 dpi
        self.bitmap_dpi.setFixedWidth(96)
        self.bitmap_dpi.setEnabled(False)
        self.bitmap_dpi.setStyleSheet(
            f"QComboBox:disabled{{color:{_TV['dim']};}}")
        self.bitmap_check.toggled.connect(self.bitmap_dpi.setEnabled)
        printer_row.addWidget(self.bitmap_dpi)
        fields.addLayout(printer_row, 0, 1)

        fields.addWidget(_flbl(tr("Kopien")), 1, 0)
        copies_row = QHBoxLayout()
        copies_row.setContentsMargins(0, 0, 0, 0)
        copies_row.setSpacing(10)
        self.copies_spin = QSpinBox()
        self.copies_spin.setRange(1, 999)
        self.copies_spin.setValue(1)
        self.copies_spin.setFixedWidth(56)
        self.copies_spin.setFixedHeight(30)
        copies_row.addWidget(self.copies_spin)
        self._collate_sorted = QRadioButton("1,2,3,1,2,3")
        self._collate_grouped = QRadioButton("1,1,2,2,3,3")
        self._collate_group = QButtonGroup(self)
        self._collate_group.addButton(self._collate_sorted, 1)
        self._collate_group.addButton(self._collate_grouped, 0)
        self._collate_sorted.setChecked(True)
        copies_row.addWidget(self._collate_sorted)
        copies_row.addWidget(self._collate_grouped)
        copies_row.addStretch()
        fields.addLayout(copies_row, 1, 1)

        fields.addWidget(_flbl(tr("Farbe")), 2, 0)
        self.color_combo = QComboBox()
        # "Drucker-Standard" sends no colour option at all, so the queue's own
        # setting decides — that is what lets a job be re-routed or configured
        # from somewhere else. Every other PDF viewer on Linux behaves this way.
        self.color_combo.addItem(tr("Drucker-Standard"), "auto")
        self.color_combo.addItem(tr("Farbe"),            "color")
        self.color_combo.addItem(tr("Graustufen"),       "mono")
        _flex(self.color_combo, 12)
        fields.addWidget(self.color_combo, 2, 1)

        rl.addLayout(fields)

        # ── Zu druckende Seiten ──────────────────────────────────────────────
        pages_box = QGroupBox(tr("ZU DRUCKENDE SEITEN"))
        pages_row = QHBoxLayout(pages_box)
        pages_row.setContentsMargins(12, 8, 12, 6)
        pages_row.setSpacing(18)
        self.radio_all     = QRadioButton(tr("Alle  (1 – {n})").format(n=n))
        self.radio_current = QRadioButton(tr("Aktuelle"))
        self.radio_range   = QRadioButton(tr("Bereich"))
        self.radio_all.setChecked(True)
        pages_row.addWidget(self.radio_all)
        pages_row.addWidget(self.radio_current)
        pages_row.addWidget(self.radio_range)
        self.range_edit = QLineEdit()
        self.range_edit.setPlaceholderText(tr("z.B.  1-3, 5, 7-9"))
        # Preferred width stays the concept's 148, but the field may shrink.
        # Locked at 148 it was the widest row in the dialog, so on a small
        # screen the dpi box and the right-hand sheet options slid out of view.
        self.range_edit.setMinimumWidth(88)
        self.range_edit.setMaximumWidth(168)
        self.range_edit.setEnabled(False)
        # Start from whatever is picked in "Seiten verwalten", written the same
        # way its own selection field writes it — _positions_to_str is shared,
        # so the two read identically rather than merely similarly. A pick here
        # is also what gets printed: the dialog opens on "Bereich" with those
        # pages, because selecting pages in the manager and then silently
        # printing the whole file is the surprise this replaces. Nothing
        # selected there means nothing here, and the radio stays on "Alle":
        # the field is ready if you want a range, not chosen on your behalf.
        picked_pages = self._selected_pages_text()
        self.range_edit.setText(picked_pages)
        self.radio_range.toggled.connect(self.range_edit.setEnabled)
        if picked_pages:
            # Checked after the connection above, so the field enables with it.
            # _sync_preview_pages is not connected yet at this point — the
            # explicit call at the end of _setup() picks the selection up for
            # the preview as well.
            self.radio_range.setChecked(True)
        pages_row.addWidget(self.range_edit)
        self.reverse_check = QCheckBox(tr("Umgekehrt"))
        pages_row.addWidget(self.reverse_check)
        pages_row.addStretch()
        rl.addWidget(pages_box)

        # ── Seitengröße & Handhabung ─────────────────────────────────────────
        handling_box = QGroupBox(
            tr("SEITENGRÖSSE & HANDHABUNG").replace("&", "&&"))
        hl = QVBoxLayout(handling_box)
        hl.setContentsMargins(12, 10, 12, 10)
        hl.setSpacing(10)

        self.handling = "size"
        self._handling_bar = _HandlingTabs()
        self._handling_bar.setObjectName("printHTabs")
        self._handling_bar.setExpanding(True)
        self._handling_bar.setDrawBase(False)
        self._handling_bar.setDocumentMode(True)
        self._handling_bar.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._handling_bar.setStyleSheet(
            f"QTabBar#printHTabs{{background:{_TV['input_bg']};"
            f"border:1px solid {_TV['input_brd']};border-radius:6px;}}"
            f"QTabBar#printHTabs::tab{{background:{_TV['input_bg']};"
            f"color:{_TV['dim']};border:none;"
            f"border-right:1px solid {_TV['input_brd']};"
            f"min-height:28px;padding:5px 8px;font-size:13px;}}"
            f"QTabBar#printHTabs::tab:last{{border-right:0;}}"
            f"QTabBar#printHTabs::tab:selected{{background:{_TV['sel_bg']};"
            f"color:{_TV['text']};font-weight:bold;"
            f"border-top:2px solid {_TV['acc']};}}"
            f"QTabBar#printHTabs::tab:hover{{background:{_TV['hover']};"
            f"color:{_TV['text']};}}")
        for label in (tr("Größe"), tr("Poster"), tr("Mehrere"), tr("Broschüre")):
            self._handling_bar.addTab(label)
        hl.addWidget(self._handling_bar)

        size_pane = QWidget()
        size_pane.setObjectName("printSizePane")
        size_pane.setStyleSheet(
            "QWidget#printSizePane{background:transparent;}")
        size_col = QVBoxLayout(size_pane)
        size_col.setContentsMargins(0, 2, 0, 2)
        size_col.setSpacing(2)
        self.scale_fit    = QRadioButton(tr("Anpassen"))
        self.scale_fixed  = QRadioButton(tr("Feste Größe"))
        self.scale_shrink = QRadioButton(tr("Verkleinern"))
        self._scale_group = QButtonGroup(self)
        for i, btn in enumerate(self._scale_buttons()):
            self._scale_group.addButton(btn, i)
            btn.setMinimumHeight(24)
        self.scale_fit.setChecked(True)
        self.scale_pct = QSpinBox()
        self.scale_pct.setRange(10, 400)
        self.scale_pct.setValue(100)
        self.scale_pct.setSuffix(" %")
        self.scale_pct.setFixedWidth(84)
        self.scale_pct.setFixedHeight(30)
        size_col.addWidget(self.scale_fit)
        fixed_row = QHBoxLayout()
        fixed_row.setContentsMargins(0, 0, 0, 0)
        fixed_row.setSpacing(8)
        fixed_row.addWidget(self.scale_fixed, 0, Qt.AlignmentFlag.AlignVCenter)
        fixed_row.addWidget(self.scale_pct, 0, Qt.AlignmentFlag.AlignVCenter)
        fixed_row.addStretch()
        size_col.addLayout(fixed_row)
        size_col.addWidget(self.scale_shrink)
        self._scale_group.idToggled.connect(lambda _i, _on: self._sync_scale_pct())
        self._sync_scale_pct()
        # Not a fourth scale mode — its own row, with air above it, so the
        # tick box is not crushed against "Verkleinern".
        size_col.addSpacing(6)
        # Was "Papierfach nach PDF-Seitengröße" — it promised a tray picked
        # per PDF page size, which no job here has ever done: one lp job
        # carries one media name, and the box has only ever meant "send no
        # media name at all". The label now says what the box does.
        self.by_page_size_check = QCheckBox(tr("Papier dem Drucker überlassen"))
        self.by_page_size_check.setMinimumHeight(24)

        def _plbl(text):
            l = QLabel(text)
            l.setStyleSheet(
                f"color:{_TV['text']};background:transparent;")
            return l

        def _pack(lyt, widgets):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(16)
            for w in widgets:
                row.addWidget(w)
            row.addStretch()
            lyt.addLayout(row)

        poster = QWidget()
        poster.setObjectName("printPosterPane")
        poster.setStyleSheet("QWidget#printPosterPane{background:transparent;}")
        po = QVBoxLayout(poster)
        po.setContentsMargins(0, 0, 0, 0)
        po.setSpacing(8)
        self.poster_pct = QSpinBox()
        self.poster_pct.setRange(10, 400)
        self.poster_pct.setValue(200)
        self.poster_pct.setSuffix(" %")
        self.poster_pct.setFixedWidth(78)
        self.poster_pct.setFixedHeight(30)
        self.poster_overlap = QSpinBox()
        self.poster_overlap.setRange(0, 50)
        self.poster_overlap.setValue(3)
        self.poster_overlap.setSuffix(" mm")
        self.poster_overlap.setFixedWidth(78)
        self.poster_overlap.setFixedHeight(30)
        _pack(po, [_plbl(tr("Kachel-Skalierung")), self.poster_pct,
                   _plbl(tr("Überlappung")), self.poster_overlap])
        self.poster_cutmarks = QCheckBox(tr("Schnittmarken"))
        self.poster_cutmarks.setChecked(True)
        self.poster_labels = QCheckBox(tr("Kachel beschriften"))
        _pack(po, [self.poster_cutmarks, self.poster_labels])

        nup = QWidget()
        nup.setObjectName("printNupPane")
        nup.setStyleSheet("QWidget#printNupPane{background:transparent;}")
        no = QVBoxLayout(nup)
        no.setContentsMargins(0, 0, 0, 0)
        no.setSpacing(8)
        self.nup_count = QComboBox()
        for c in (2, 4, 6, 9, 16):
            self.nup_count.addItem(str(c), c)
        self.nup_count.setCurrentIndex(1)          # 4
        self.nup_count.setFixedWidth(64)
        self.nup_order = QComboBox()
        self.nup_order.addItem(tr("Horizontal"), "h")
        self.nup_order.addItem(tr("Horizontal umgekehrt"), "hr")
        self.nup_order.addItem(tr("Vertikal"), "v")
        self.nup_order.addItem(tr("Vertikal umgekehrt"), "vr")
        self.nup_order.setMaximumWidth(220)
        _flex(self.nup_order, 12)
        _pack(no, [_plbl(tr("Seiten / Bogen")), self.nup_count,
                   _plbl(tr("Reihenfolge")), self.nup_order])
        self.nup_border = QCheckBox(tr("Seitenrahmen"))
        self.nup_border.setChecked(True)
        self.nup_rotate = QCheckBox(tr("Automatisch drehen"))
        self.nup_rotate.setChecked(True)
        _pack(no, [self.nup_border, self.nup_rotate])

        booklet = QWidget()
        booklet.setObjectName("printBookletPane")
        booklet.setStyleSheet(
            "QWidget#printBookletPane{background:transparent;}")
        bo = QVBoxLayout(booklet)
        bo.setContentsMargins(0, 0, 0, 0)
        bo.setSpacing(8)
        self.booklet_side = QComboBox()
        self.booklet_side.addItem(tr("Beide Seiten"), "both")
        self.booklet_side.addItem(tr("Nur Vorderseite"), "front")
        self.booklet_side.addItem(tr("Nur Rückseite"), "back")
        self.booklet_side.setMinimumWidth(148)
        _flex(self.booklet_side, 12)
        self.booklet_bind = QComboBox()
        self.booklet_bind.addItem(tr("Links"), "left")
        self.booklet_bind.addItem(tr("Rechts"), "right")
        self.booklet_bind.setMinimumWidth(148)
        _flex(self.booklet_bind, 8)
        _pack(bo, [_plbl(tr("Bogen")), self.booklet_side,
                   _plbl(tr("Bindung")), self.booklet_bind])
        sig = max(1, (n + 3) // 4)
        self.booklet_from = QSpinBox()
        self.booklet_from.setRange(1, sig)
        self.booklet_from.setValue(1)
        self.booklet_from.setFixedWidth(56)
        self.booklet_from.setFixedHeight(30)
        self.booklet_to = QSpinBox()
        self.booklet_to.setRange(1, sig)
        self.booklet_to.setValue(sig)
        self.booklet_to.setFixedWidth(56)
        self.booklet_to.setFixedHeight(30)
        self.booklet_rotate = QCheckBox(tr("Automatisch drehen"))
        self.booklet_rotate.setChecked(True)
        _pack(bo, [_plbl(tr("Blätter")), self.booklet_from,
                   QLabel(tr("bis")), self.booklet_to, self.booklet_rotate])

        pane_host = QWidget()
        pane_host.setObjectName("printPaneHost")
        # The app sheet paints every QWidget with the window background, which
        # is darker than the group box. Without this the scale options sat in
        # a dark band that looked like a hole in the group.
        pane_host.setStyleSheet(
            "QWidget#printPaneHost{background:transparent;}")
        pane_host.setMinimumHeight(96)
        ph = QVBoxLayout(pane_host)
        ph.setContentsMargins(0, 0, 0, 0)
        ph.setSpacing(0)
        self._handling_panes = {
            "size": size_pane, "poster": poster, "nup": nup, "booklet": booklet}
        for pane in self._handling_panes.values():
            pane.setMinimumHeight(84)
            ph.addWidget(pane)
            pane.hide()
        ph.addWidget(self.by_page_size_check)
        size_pane.show()
        self._size_pane = size_pane
        hl.addWidget(pane_host)
        self._handling_bar.currentChanged.connect(self._on_handling_tab)
        for w, sig in (
                (self.poster_pct, "valueChanged"),
                (self.poster_overlap, "valueChanged"),
                (self.poster_cutmarks, "toggled"),
                (self.poster_labels, "toggled"),
                (self.nup_count, "currentIndexChanged"),
                (self.nup_order, "currentIndexChanged"),
                (self.nup_border, "toggled"),
                (self.nup_rotate, "toggled"),
                (self.booklet_side, "currentIndexChanged"),
                (self.booklet_bind, "currentIndexChanged"),
                (self.booklet_from, "valueChanged"),
                (self.booklet_to, "valueChanged"),
                (self.booklet_rotate, "toggled")):
            getattr(w, sig).connect(self._sync_preview)

        footer = QWidget()
        footer.setObjectName("printSheetOpts")
        footer.setStyleSheet(
            f"QWidget#printSheetOpts{{background:transparent;"
            f"border-top:1px solid {_TV['border']};}}")
        fg = QGridLayout(footer)
        fg.setContentsMargins(0, 8, 0, 0)
        fg.setHorizontalSpacing(8)
        fg.setVerticalSpacing(8)
        fg.setColumnMinimumWidth(0, 110)
        fg.setColumnStretch(1, 1)
        fg.setColumnStretch(2, 1)

        orient_row = QHBoxLayout()
        orient_row.setContentsMargins(0, 0, 0, 0)
        orient_row.setSpacing(4)
        self._orient_group = QButtonGroup(self)
        self._orient_group.setExclusive(True)
        self._orient_btns = []
        for i, name in enumerate((
                tr("Automatisch"), tr("Hochformat"), tr("Querformat"))):
            b = QPushButton()
            b.setCheckable(True)
            b.setObjectName("printOrientBtn")
            b.setFixedSize(34, 30)
            b.setIconSize(QSize(20, 18))
            # Name for assistive tech only. A tooltip here is the hover
            # popup this dialog does not show.
            b.setAccessibleName(name)
            b.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            self._orient_group.addButton(b, i)
            self._orient_btns.append(b)
            orient_row.addWidget(b)
        orient_row.addStretch()
        self._orient_btns[0].setChecked(True)
        footer.setStyleSheet(
            footer.styleSheet() +
            f"QPushButton#printOrientBtn{{background:{_TV['input_bg']};"
            f"color:{_TV['dim']};border:1px solid {_TV['input_brd']};"
            f"border-radius:5px;padding:4px;}}"
            f"QPushButton#printOrientBtn:checked{{border-color:{_TV['acc']};"
            f"color:{_TV['acc']};background:{_TV['sel_bg']};}}"
            f"QPushButton#printOrientBtn:hover{{border-color:{_TV['acc']};}}")
        self._sync_orient_icons()
        def _orient_changed(*_):
            if _is_gone(self):
                return
            self._sync_orient_icons()
            self._sync_preview()
        self._orient_group.idToggled.connect(_orient_changed)
        fg.addLayout(orient_row, 0, 0)

        paper_row = QHBoxLayout()
        paper_row.setContentsMargins(0, 0, 0, 0)
        paper_row.setSpacing(8)
        self.paper_combo = QComboBox()
        _flex(self.paper_combo, 12)
        paper_row.addWidget(self.paper_combo, 1)
        self.paper_w_mm = QSpinBox()
        self.paper_w_mm.setRange(10, 2000); self.paper_w_mm.setValue(320)
        self.paper_w_mm.setSuffix(" mm"); self.paper_w_mm.setFixedWidth(80)
        self.paper_h_mm = QSpinBox()
        self.paper_h_mm.setRange(10, 2000); self.paper_h_mm.setValue(450)
        self.paper_h_mm.setSuffix(" mm"); self.paper_h_mm.setFixedWidth(80)
        self._paper_x = QLabel("×")
        for w in (self.paper_w_mm, self._paper_x, self.paper_h_mm):
            w.setVisible(False)
            paper_row.addWidget(w)
        self.paper_combo.currentIndexChanged.connect(self._sync_custom_paper)
        for box in (self.paper_w_mm, self.paper_h_mm):
            box.valueChanged.connect(self._sync_preview)
        fg.addLayout(paper_row, 0, 1)

        self.source_combo = QComboBox()
        self.source_combo.addItem(tr("Fach: Standard"), None)
        _flex(self.source_combo, 12)
        self.source_combo.setEnabled(False)
        self._source_keyword = None
        fg.addWidget(self.source_combo, 0, 2)

        self.duplex_check = QCheckBox(tr("Beidseitig"))
        fg.addWidget(self.duplex_check, 1, 0)

        self.duplex_edge_combo = QComboBox()
        self.duplex_edge_combo.addItem(tr("Lange Seite (Buch)"),       "long")
        self.duplex_edge_combo.addItem(tr("Kurze Seite (Notizblock)"), "short")
        _flex(self.duplex_edge_combo, 14)
        self.duplex_edge_combo.setEnabled(False)
        self.duplex_check.toggled.connect(self.duplex_edge_combo.setEnabled)
        fg.addWidget(self.duplex_edge_combo, 1, 1)
        self._duplex_loading = QLabel(tr(_LOADING_PRINTER_DEFAULTS))
        self._duplex_loading.setObjectName("dimLabel")
        self._duplex_loading.setWordWrap(True)
        self._duplex_loading.hide()
        fg.addWidget(self._duplex_loading, 1, 0, 1, 2)
        for control in (self.duplex_check, self.duplex_edge_combo):
            policy = control.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            control.setSizePolicy(policy)

        # Acrobat's "Comments & Forms": which of the interactive layer goes
        # on paper. Default is "Dokument" — the page and the filled-in
        # fields, no review comments — which is what a copy shop almost
        # always wants, and what Acrobat itself opens on. It sits here, with
        # the sheet options, rather than up in the printer grid: the same
        # slot the colour-space dropdown had.
        self.comments_combo = QComboBox()
        self.comments_combo.addItem(tr("Dokument"), DOCUMENT)
        self.comments_combo.addItem(tr("Dokument und Markierungen"),
                                    DOCUMENT_AND_MARKUPS)
        self.comments_combo.addItem(tr("Dokument und Stempel"),
                                    DOCUMENT_AND_STAMPS)
        self.comments_combo.addItem(tr("Nur Formularfelder"),
                                    FORM_FIELDS_ONLY)
        _flex(self.comments_combo, 12)
        fg.addWidget(self.comments_combo, 1, 2)

        hl.addWidget(footer)
        rl.addWidget(handling_box)

        self._settings_touched = False
        self._applying = False
        self._use_system_printer_defaults = False
        self._queue_request = None
        self._duplex_touched = False
        self.duplex_check.toggled.connect(self._note_duplex_change)
        self.duplex_edge_combo.currentIndexChanged.connect(self._note_duplex_change)

        rl.addStretch(1)

        # ── Pinned action bar (status + buttons), always visible ────────────
        # Lives in the dialog's vertical layout, OUTSIDE the scroll area, so the
        # Print button is never clipped when the settings don't fit the height.
        bottom = QWidget()
        self._action_bar = bottom
        bottom.setObjectName("printActionBar")
        bottom.setStyleSheet(
            f"QWidget#printActionBar{{background:{_TV['panel_bg']};"
            f"border-top:1px solid {_TV['border']};}}")
        bl = QHBoxLayout(bottom)
        bl.setContentsMargins(18, 10, 18, 12)
        bl.setSpacing(8)
        # Fixed, and tall enough for the button's own min-height plus these
        # margins. A bar of 52px let the 32px button plus its padding paint
        # past the window edge, which is the bottom looking cut off.
        bottom.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Fixed)

        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("dimLabel")
        self.status_lbl.setWordWrap(True)
        # Concept `.actions`: status left, Abbrechen + Drucken right, one row.
        # Stretch keeps the buttons pinned while a long unembedded-fonts
        # notice can still wrap.
        self.status_lbl.setMinimumHeight(16)
        bl.addWidget(self.status_lbl, 1)

        cancel_btn = QPushButton(tr("Abbrechen"))
        cancel_btn.setObjectName("secondaryBtn")
        cancel_btn.clicked.connect(self.close)
        bl.addWidget(cancel_btn)
        print_btn = QPushButton(tr("  Drucken  "))
        self.print_btn = print_btn
        print_btn.setObjectName("actionBtn")
        print_btn.setMinimumWidth(112)
        print_btn.clicked.connect(self._do_print)
        bl.addWidget(print_btn)
        # sizeHint already includes the stylesheet's padding. The margins
        # above are on top of that. A short fixed bar clipped the buttons.
        bottom.setMinimumHeight(
            max(print_btn.sizeHint().height(), cancel_btn.sizeHint().height())
            + 10 + 12)

        outer.addWidget(bottom)

        # Deliver print-job results from the worker thread to the GUI thread.
        self._print_status.connect(self._on_print_status)
        self._print_finished.connect(self._finish)
        self._print_failed.connect(self._on_print_failed)
        self._print_qt_send.connect(lambda a: self._qt_send_to_printer(*a))
        self._preview.availability_changed.connect(self._on_preview_availability)
        self._on_preview_availability(self._preview.ready_for_print())

        for widget, signal in (
                (self.paper_combo, "currentIndexChanged"),
                (self._orient_group, "idToggled"),
                (self.color_combo, "currentIndexChanged"),
                (self._scale_group, "idToggled"),
                (self.scale_pct, "valueChanged"),
                (self.source_combo, "currentIndexChanged"),
                (self.duplex_edge_combo, "currentIndexChanged"),
                (self._collate_sorted, "toggled"),
                (self.duplex_check, "toggled"),
                (self.comments_combo, "currentIndexChanged"),
                (self._handling_bar, "currentChanged"),
                (self.poster_pct, "valueChanged"),
                (self.poster_overlap, "valueChanged"),
                (self.poster_cutmarks, "toggled"),
                (self.poster_labels, "toggled"),
                (self.nup_count, "currentIndexChanged"),
                (self.nup_order, "currentIndexChanged"),
                (self.nup_border, "toggled"),
                (self.nup_rotate, "toggled"),
                (self.booklet_side, "currentIndexChanged"),
                (self.booklet_bind, "currentIndexChanged"),
                (self.booklet_from, "valueChanged"),
                (self.booklet_to, "valueChanged"),
                (self.booklet_rotate, "toggled"),
                (self.by_page_size_check, "toggled")):
            getattr(widget, signal).connect(self._note_user_change)

        # All widgets created — populate printers (triggers _on_printer_changed)
        self._load_printers()
        self._unembedded = []
        self._print_differs = False
        self._fonts_check_started = True
        self._check_fonts()

        # Live preview: update whenever any print-affecting setting changes
        self._scale_group.idToggled.connect(lambda *_: self._sync_preview())
        self.scale_pct.valueChanged.connect(self._sync_preview)
        self.paper_combo.currentIndexChanged.connect(self._sync_preview)
        for field in (self.paper_w_mm, self.paper_h_mm):
            field.valueChanged.connect(self._sync_preview)
            field.valueChanged.connect(self._note_user_change)
        self.by_page_size_check.toggled.connect(self._sync_preview)
        self.comments_combo.currentIndexChanged.connect(self._sync_preview)

        # Preview follows the page selection (all / current page / range)
        self.radio_all.toggled.connect(self._sync_preview_pages)
        self.radio_current.toggled.connect(self._sync_preview_pages)
        self.radio_range.toggled.connect(self._sync_preview_pages)
        self.range_edit.textChanged.connect(self._sync_preview_pages)
        self.reverse_check.toggled.connect(self._sync_preview_pages)
        self._sync_preview_pages()
        self._sync_preview()

        self._make_enter_print(print_btn, cancel_btn)

    def _make_enter_print(self, print_btn, cancel_btn):
        """Enter prints, the way Enter runs a tool in every panel.

        Every QPushButton in a QDialog is autoDefault, so Qt made the first one
        in tab order the default — and the first one here belongs to the
        embedded preview, whose ◀ ▶ arrows are built in printing/preview.py.
        Enter turned the preview page instead of printing: not a missing
        feature so much as the key already being spoken for by the wrong
        control.

        Cleared on every button and granted back to these two, rather than
        named button by button, so a control added to the sidebar or the
        preview later cannot quietly take Enter over again. Cancel keeps it
        because a focused Cancel that prints on Enter is how a copyshop
        discovers it has printed a hundred sheets it did not want.
        """
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
            btn.setDefault(False)
        for btn in (print_btn, cancel_btn):
            btn.setAutoDefault(True)
        print_btn.setDefault(True)

    def _current_page_pos(self):
        """Position of the page the viewer is showing, or None if unknown.

        Shared by the preview and the print job so they can never disagree
        about which page "Aktuelle Seite" means."""
        parent = owning_tab(self.parent())
        if parent is not None and getattr(parent, "single", None) is not None:
            pos = parent.single._current
            if 0 <= pos < len(self.model.order):
                return pos
        return None

    def _ordered_pages(self, pages):
        """Apply Umgekehrt to an already-resolved page list."""
        if not pages:
            return pages
        if self.reverse_check.isChecked():
            return list(reversed(pages))
        return pages

    def _preview_pages(self):
        """Page positions the preview should show for the current selection.

        Quiet counterpart to _get_pages() — never touches the status label.
        Returns a list of 0-based positions, or None if the range is currently
        incomplete/invalid (caller then leaves the preview unchanged).
        """
        n = len(self.model.order)
        if self.radio_current.isChecked():
            cur = self._current_page_pos()
            return None if cur is None else self._ordered_pages([cur])
        if self.radio_range.isChecked():
            text = self.range_edit.text().strip()
            if not text:
                # Same as _get_pages(): no range given, nothing to preview —
                # the caller leaves the previous preview in place.
                return None
            # Same rules as _get_pages(), deliberately: this used to silently
            # clamp, so "5-99" on a ten-page file previewed pages 5–10 and then
            # printing rejected it. The preview must not show a job that will
            # not run.
            pages = []
            try:
                for part in text.split(","):
                    part = part.strip()
                    if not part:
                        continue
                    if "-" in part:
                        a, b = part.split("-", 1)
                        lo, hi = int(a.strip()), int(b.strip())
                        if lo < 1 or hi > n or lo > hi:
                            return None
                        pages.extend(range(lo - 1, hi))
                    else:
                        p = int(part)
                        if p < 1 or p > n:
                            return None
                        pages.append(p - 1)
            except ValueError:
                return None
            pages = [p for p in sorted(set(pages)) if 0 <= p < n]
            return self._ordered_pages(pages) or None
        return self._ordered_pages(list(range(n)))   # "Alle Seiten"

    def _sync_preview_pages(self):
        pages = self._preview_pages()
        if pages:   # None/empty → leave the current preview in place
            # Booklet sheet ranges refer to the selected signature, not to
            # the source file's page count. Keep an "all sheets" endpoint
            # following the new selection, and clamp explicit endpoints.
            total = max(1, (len(pages) + 3) // 4)
            end = self.booklet_to.value()
            all_sheets = end == self.booklet_to.maximum()
            for spin in (self.booklet_from, self.booklet_to):
                spin.blockSignals(True)
                spin.setMaximum(total)
            if all_sheets:
                self.booklet_to.setValue(total)
            if self.booklet_from.value() > self.booklet_to.value():
                self.booklet_to.setValue(self.booklet_from.value())
            for spin in (self.booklet_from, self.booklet_to):
                spin.blockSignals(False)
            self._preview.set_pages(pages)
            self._sync_preview()

    def _load_printers(self):
        """Populate the printer combo.

        Enumerating printers via CUPS (QPrinterInfo.availablePrinters() or
        `lpstat -e`) takes ~1–2 s — doing it during construction froze the whole
        dialog before it appeared. Instead the dialog opens instantly with a
        placeholder and the list is fetched in a background thread (subprocess —
        safe off the GUI thread, unlike Qt's print classes).

        Later opens show the previous result immediately and enumerate again
        behind it, so the list is both instant and current. The combo is only
        rebuilt if the answer differs.
        """
        self.printer_combo.clear()

        # The cache is a head start, not the answer: show last time's list at
        # once so the dialog is usable immediately, then enumerate anyway. A
        # printer plugged in while the app was running used to be invisible
        # until a restart, because this returned here and never asked again.
        if _PRINTER_LIST_CACHE is not None:
            names, default = _PRINTER_LIST_CACHE
            self._apply_printer_list(names, default)
        else:
            # Print to PDF does not need the queue list. It is usable while
            # lpstat is still answering; the placeholder under it is not a
            # printer and is replaced when the list arrives.
            self.printer_combo.addItem(tr("In PDF drucken"), PDF_PRINTER)
            self.printer_combo.addItem(tr("Drucker werden geladen…"), "none")
            self.printer_combo.setCurrentIndex(1)
        self._printers_loaded.connect(self._on_printers_enumerated)

        import weakref
        self_ref = weakref.ref(self)

        def _bg(job):
            names, default = [], ""
            try:
                # 15s: enumerating queues, which is local and near-instant —
                # generous headroom for a CUPS server having a slow moment.
                r = _run_capturing(["lpstat", "-e"], timeout=15)
                names = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
            except Exception:
                logging.debug("lpstat -e failed; trying Qt", exc_info=True)
            if not names:
                # Fallback to Qt enumeration if lpstat is unavailable
                try:
                    from PyQt6.QtPrintSupport import QPrinterInfo
                    names = list(QPrinterInfo.availablePrinterNames())
                except Exception:
                    logging.debug("Qt found no printers either", exc_info=True)
            try:
                # 10s: the same query as above, one line instead of a list.
                r = _run_capturing(["lpstat", "-d"], timeout=10)
                out = r.stdout.strip()
                if ":" in out:
                    cand = out.split(":", 1)[1].strip()
                    if cand in names:
                        default = cand
            except Exception:
                logging.debug("lpstat -d failed; no system default", exc_info=True)
            obj = self_ref()
            if obj is not None and not job.cancelled:
                try:
                    obj._printers_loaded.emit(names, default)
                except RuntimeError:
                    pass   # dialog closed
        from tools.jobs import submit
        submit(_bg, owner=self, name="printer-list")

    PAPER_CUSTOM = "__custom__"      # combo entry, not a media name

    def _sync_custom_paper(self):
        """Show the two millimetre boxes only for "Benutzerdefiniert"."""
        on = self.paper_combo.currentData() == self.PAPER_CUSTOM
        for w in (self.paper_w_mm, self._paper_x, self.paper_h_mm):
            w.setVisible(on)

    def selected_paper(self):
        """The media name for the job, or "" to leave the paper alone.

        "" is not a size and is never sent: the queue keeps whatever it is set
        to. That is the right answer far more often than naming one — the
        operator has already loaded the stock and picked the tray, and a size
        named here can only agree with that or override it wrongly.
        """
        data = self.paper_combo.currentData()
        if data == self.PAPER_CUSTOM:
            from tools.printing.spool import custom_paper_key
            return custom_paper_key(self.paper_w_mm.value(),
                                    self.paper_h_mm.value())
        return data or ""

    def prints_as_bitmap(self):
        """Whether this job is rasterised here rather than sent as a PDF.

        Sent as a PDF, the file is interpreted a second time — by Ghostscript
        and then the printer — and a font the file only references is resolved
        again there, to something other than what pdfium chose for the preview.
        Rasterising is what makes the paper match the screen, because it is the
        preview's own renderer that draws it.
        """
        return self.bitmap_check.isChecked()

    def _raster_dpi(self, printer_dpi):
        """The resolution to rasterise at: the operator's choice when they have
        asked for a bitmap, the printer's own resolution otherwise."""
        if self.prints_as_bitmap():
            return self.bitmap_dpi.currentData() or 300
        return printer_dpi

    def _check_fonts(self):
        """Warn when the print path will not reproduce the preview.

        The first version of this asked whether the fonts were embedded, which
        is one reason among several and not the one that turned up first in
        practice: a file whose fonts *were* embedded still printed wrong, and
        got no warning at all. Every other reason — a broken font program, a
        Type 3, a bad CID map — would have slipped past the same way, because
        each is a separate thing to think of.

        So the question asked is the operator's own: put a page through the
        print path and draw the result with the preview's renderer. If it
        still looks the same, there is nothing to say. The font list is kept
        alongside it, as the usual explanation for a page that does not.

        Off the GUI thread. It runs Ghostscript over a single page and renders
        twice — about a quarter of a second, and the same on a 500-page
        document as on a one-page one — which is still far too long to spend
        in a dialog that is supposed to appear at once.
        """
        self._fonts_checked.connect(self._on_fonts_checked)
        import weakref
        self_ref = weakref.ref(self)

        def _bg(job):
            names, differs = [], False
            check_path = self.pdf_path
            try:
                from tools.panels._prepress import unembedded_fonts
                from tools._base import ensure_view_snapshot
                # The warning compares the print with the preview — and the
                # preview shows the page-manager view (order, rotations,
                # inserted pages), not the file on disk. Check that view:
                # an unedited model returns the base path untouched, an
                # edited one is flattened first, so the comparison runs
                # against the document the operator is looking at.
                check_path = ensure_view_snapshot(self.pdf_path)
                names = sorted(unembedded_fonts(check_path))
            except Exception:
                logging.debug("could not check the fonts of %s",
                              self.pdf_path, exc_info=True)
            if job.cancelled:
                return
            try:
                from tools.printing.spool import print_path_redraws_the_page
                # None means it could not be checked — no Ghostscript, an
                # unreadable page. Not knowing is not the same as a problem.
                differs = bool(print_path_redraws_the_page(check_path))
            except Exception:
                logging.debug("could not compare the print path with the "
                              "preview for %s", self.pdf_path, exc_info=True)
            obj = self_ref()
            if obj is None or job.cancelled or _is_gone(obj):
                return
            try:
                obj._fonts_checked.emit(names, differs)
            except RuntimeError:
                pass   # dialog closed between the check above and here
        from tools.jobs import submit
        submit(_bg, owner=self, name="font-check")

    def _on_fonts_checked(self, names, differs):
        self._unembedded = list(names)
        self._print_differs = bool(differs)
        if not differs:
            # Unembedded fonts that Ghostscript replaces with the same metrics
            # print correctly, and most documents have some — warning about
            # every one of them is how a warning stops being read.
            return
        if names:
            shown = ", ".join(names[:3]) + ("…" if len(names) > 3 else "")
            self.status_lbl.setText(tr(
                "Achtung: Der Ausdruck wird anders aussehen als die Vorschau "
                "— die Schriften {p1} sind nicht eingebettet. „Als Bitmap "
                "drucken“ druckt genau das, was die Vorschau zeigt."
            ).format(p1=shown))
        else:
            self.status_lbl.setText(tr(
                "Achtung: Der Ausdruck wird anders aussehen als die Vorschau. "
                "Die Schriften der Datei ueberstehen den Druckweg nicht. "
                "„Als Bitmap drucken“ druckt genau das, was die Vorschau "
                "zeigt."))

    def _note_user_change(self, *_):
        if not self._applying:
            self._settings_touched = True

    def _note_duplex_change(self, *_):
        if not self._applying:
            self._duplex_touched = True
            self._remember_duplex_choice()

    def _remember_duplex_choice(self):
        """Store the sides choice for the printer it was made on, at once.

        Remembering only when a job succeeded left a choice made but not yet
        printed invisible until the job ran: cancel the dialog, and the next
        open started one-sided. Written here it sticks across sessions, and
        the next *open* restores it — _restore_saved reads the same store. A
        switch does not carry it: the target printer starts from its
        system-defined default, and the remembered job is an open's, not a
        switch's."""
        name = self.printer_combo.currentData()
        if not name or name in ("lp", "none"):
            return
        try:
            saved = prefs.for_printer(name)
            saved["duplex"] = self.duplex_check.isChecked()
            saved["duplex_edge"] = self.duplex_edge_combo.currentData() or "long"
            prefs.remember(name, saved)
        except Exception:
            logging.debug("print: could not remember the duplex choice",
                          exc_info=True)

    def _load_queue_info(self, printer_name):
        """Refresh system defaults on each switch, off the GUI thread."""
        self._queue_request = None
        self._source_keyword = None
        self.source_combo.setEnabled(False)
        while self.source_combo.count() > 1:
            self.source_combo.removeItem(1)
        if not printer_name or printer_name in ("lp", "none"):
            return
        cached = _QUEUE_INFO_CACHE.get(printer_name)
        if cached is not None and not self._use_system_printer_defaults:
            self._apply_queue_info(printer_name, cached)
            return
        from tools.jobs import submit
        import weakref
        self_ref = weakref.ref(self)
        request = self._queue_request = object()
        self._set_duplex_defaults_loading(self._use_system_printer_defaults)

        def _ask(job):
            return {"sources": paper_sources(printer_name),
                    "defaults": queue_defaults(printer_name)}

        def _done(info):
            # A plain callable connected to the job's signal is not tied to
            # the dialog's lifetime: lpoptions can answer after the dialog is
            # gone, and touching a deleted dialog does not raise, it takes
            # the process down. Every other worker result here checks like
            # this one does now.
            obj = self_ref()
            if obj is not None and not _is_gone(obj) and obj._queue_request is request:
                obj._queue_request = None
                obj._apply_queue_info(printer_name, info)
                obj._set_duplex_defaults_loading(False)
                obj._clear_printer_defaults_status()

        submit(_ask, owner=self, name="queue-info", on_done=_done,
               on_error=lambda _: _done({}))

    def _set_duplex_defaults_loading(self, loading):
        # An unchecked placeholder looks like a one-sided setting. Reveal the
        # controls only after applying the selected queue's answer.
        self.duplex_check.setVisible(not loading)
        self.duplex_edge_combo.setVisible(not loading)
        self._duplex_loading.setVisible(loading)

    def _clear_printer_defaults_status(self):
        if self.status_lbl.text() == tr(_LOADING_PRINTER_DEFAULTS):
            self.status_lbl.clear()

    def _apply_queue_info(self, printer_name, info):
        _QUEUE_INFO_CACHE[printer_name] = info
        if printer_name != self.printer_combo.currentData():
            return                       # the user picked another printer
        self._applying = True
        try:
            self._apply_queue_info_now(printer_name, info)
        finally:
            self._applying = False

    def _apply_queue_info_now(self, printer_name, info):

        # ── The trays ────────────────────────────────────────────────────────
        while self.source_combo.count() > 1:
            self.source_combo.removeItem(1)
        found = info.get("sources")
        if found:
            keyword, choices, default = found
            # The keyword is a property of the queue, not of the entry, so it
            # is held here and only the choice goes in the combo. Item data has
            # to be a plain string: QComboBox.findData compares Python objects
            # by identity, so a tuple rebuilt from parsed text never matches the
            # one that was stored — which is exactly what a remembered tray is.
            self._source_keyword = keyword
            for choice in choices:
                label = choice + (tr("  (Standard)") if choice == default else "")
                self.source_combo.addItem(label, choice)
            self.source_combo.setEnabled(True)
        else:
            # A queue with one tray, or none it will talk about. A combo with a
            # single entry would only be something else to read.
            self._source_keyword = None
            self.source_combo.setEnabled(False)

        if self._use_system_printer_defaults:
            # A switch resets to the system-defined default: the queue's duplex
            # setting when it reports one, one-sided when it has none. The
            # remembered job is what an *open* restores, not a switch — only an
            # edit made since the switch is flagged, and an answer that took a
            # second to arrive may not undo it.
            if not self._duplex_touched:
                defaults = info.get("defaults") or {}
                self.duplex_check.setChecked(defaults.get("duplex") is True)
                edge = "short" if defaults.get("duplex_edge") == "short" else "long"
                self.duplex_edge_combo.setCurrentIndex(self.duplex_edge_combo.findData(edge))
        elif not self._settings_touched:
            self._restore_saved(printer_name)
        self._sync_preview()

    # ── Remembering what was used last ───────────────────────────────────────

    def _current_settings(self):
        """The dialog's settings, in the shape prefs stores them."""
        opts = self._handling_opts()
        return {
            "paper":        self.paper_combo.currentData(),
            "paper_w":      self.paper_w_mm.value(),
            "paper_h":      self.paper_h_mm.value(),
            "orientation":  self.orient_idx,
            "color":        self.color_combo.currentData(),
            "scale":        self._scale_index(),
            "collate":      self.collate,
            "duplex":       self.duplex_check.isChecked(),
            "duplex_edge":  self.duplex_edge_combo.currentData(),
            "paper_source": ([self._source_keyword, self.source_combo.currentData()]
                             if self._source_keyword and self.source_combo.currentData()
                             else None),
            "comments_forms": self.comments_combo.currentData(),
            "handling":     self.handling,
            "by_page_size": self.by_page_size_check.isChecked(),
            "tile_pct":     opts["tile_pct"],
            "overlap_mm":   opts["overlap_mm"],
            "cut_marks":    opts["cut_marks"],
            "labels":       opts["labels"],
            "nup_count":    opts["count"],
            "nup_order":    opts["order"],
            "nup_border":   opts["border"],
            "nup_rotate":   opts["nup_rotate"],
            "booklet_bind": opts["bind"],
            "booklet_side": opts["side"],
            "booklet_rotate": opts["booklet_rotate"],
        }

    def _restore_saved(self, printer_name):
        """Re-apply what this printer was last used with.

        Every field is optional and every one is checked against what the combo
        actually offers now — a saved paper size or tray may simply not exist on
        this queue any more, and a stale setting must not silently change what
        gets printed.
        """
        saved = prefs.for_printer(printer_name)
        if not saved:
            return

        def _combo_by_data(combo, value):
            if value is None:
                return
            idx = combo.findData(value)
            if idx >= 0:
                combo.setCurrentIndex(idx)

        def _combo_by_index(combo, value):
            if isinstance(value, int) and 0 <= value < combo.count():
                combo.setCurrentIndex(value)

        self.paper_combo.blockSignals(True)
        self.paper_w_mm.blockSignals(True)
        self.paper_h_mm.blockSignals(True)
        try:
            if isinstance(saved.get("paper_w"), int):
                self.paper_w_mm.setValue(saved["paper_w"])
            if isinstance(saved.get("paper_h"), int):
                self.paper_h_mm.setValue(saved["paper_h"])
            _combo_by_data(self.paper_combo, saved.get("paper"))
        finally:
            self.paper_combo.blockSignals(False)
            self.paper_w_mm.blockSignals(False)
            self.paper_h_mm.blockSignals(False)
        self._sync_custom_paper()
        self._set_orient_idx(saved.get("orientation"))
        _combo_by_data(self.color_combo, saved.get("color"))
        self._set_scale_index(saved.get("scale"))
        # Not the percentage. It is reset to 100 % when the dialog closes
        # and is not a remembered setting — restoring it here is how a
        # one-off 70 % came back on the next job.
        _combo_by_data(self.comments_combo, saved.get("comments_forms"))
        if isinstance(saved.get("collate"), bool):
            (self._collate_sorted if saved["collate"]
             else self._collate_grouped).setChecked(True)
        if isinstance(saved.get("duplex"), bool):
            self.duplex_check.setChecked(saved["duplex"])
        _combo_by_data(self.duplex_edge_combo, saved.get("duplex_edge"))
        self.duplex_edge_combo.setEnabled(self.duplex_check.isChecked())
        source = saved.get("paper_source")
        # Only if this queue still uses the same keyword: a tray remembered from
        # a driver queue means nothing on a driverless one.
        if source and len(source) == 2 and source[0] == self._source_keyword:
            _combo_by_data(self.source_combo, source[1])

        if isinstance(saved.get("by_page_size"), bool):
            self.by_page_size_check.setChecked(saved["by_page_size"])
        if isinstance(saved.get("tile_pct"), int):
            self.poster_pct.setValue(saved["tile_pct"])
        if isinstance(saved.get("overlap_mm"), int):
            self.poster_overlap.setValue(saved["overlap_mm"])
        if isinstance(saved.get("cut_marks"), bool):
            self.poster_cutmarks.setChecked(saved["cut_marks"])
        if isinstance(saved.get("labels"), bool):
            self.poster_labels.setChecked(saved["labels"])
        # Unknown nup counts (a stale 3, a typo) fall back to 4, the default.
        if "nup_count" in saved:
            nup_idx = self.nup_count.findData(saved.get("nup_count"))
            self.nup_count.setCurrentIndex(nup_idx if nup_idx >= 0 else 1)
        _combo_by_data(self.nup_order, saved.get("nup_order"))
        if isinstance(saved.get("nup_border"), bool):
            self.nup_border.setChecked(saved["nup_border"])
        if isinstance(saved.get("nup_rotate"), bool):
            self.nup_rotate.setChecked(saved["nup_rotate"])
        _combo_by_data(self.booklet_bind, saved.get("booklet_bind"))
        _combo_by_data(self.booklet_side, saved.get("booklet_side"))
        if isinstance(saved.get("booklet_rotate"), bool):
            self.booklet_rotate.setChecked(saved["booklet_rotate"])
        # Tab last, so the preview sees the restored options.
        if saved.get("handling"):
            self._set_handling(saved["handling"])

    def _on_printers_enumerated(self, names, default):
        """A fresh enumeration has come back from the background thread.

        Usually it says exactly what the cache already said, and then there is
        nothing to do — rebuilding the combo under someone who is using it is
        worse than not refreshing at all. Only a real change redraws, and it
        keeps whatever printer is selected if that printer still exists.

        The cache is shared, and it is not the whole question: another dialog's
        job can set it while this dialog still shows the loading placeholder,
        and then an answer identical to the cache is the only thing that can
        fill this combo in. Compare against what the combo shows as well — a
        dialog stuck on the placeholder has to take the answer."""
        listed = [self.printer_combo.itemData(i)
                  for i in range(self.printer_combo.count())]
        if _PRINTER_LIST_CACHE == (list(names), default) and \
                listed == [PDF_PRINTER] + list(names):
            return
        current = self.printer_combo.currentData()
        self._apply_printer_list(names, default,
                                 keep=current if current not in (None, "none") else None)

    def _apply_printer_list(self, names, default, keep=None):
        """Populate the combo from an enumerated printer list (GUI thread)."""
        global _PRINTER_LIST_CACHE
        _PRINTER_LIST_CACHE = (list(names), default)
        was_selected = self.printer_combo.currentData()

        try:
            self.printer_combo.currentIndexChanged.disconnect(self._on_printer_changed)
        except TypeError:
            pass   # not connected yet

        self.printer_combo.blockSignals(True)
        self.printer_combo.clear()
        self.printer_combo.setEnabled(True)
        # Always, and first — including when the machine has no queue at
        # all. A dead "Kein Drucker gefunden" row is not a way to get the
        # pages out; this is.
        self.printer_combo.addItem(tr("In PDF drucken"), PDF_PRINTER)
        for nm in names:
            self.printer_combo.addItem(nm, nm)
        # The one used last, if it is still there; otherwise the system default.
        # Reopening on the printer you actually print to is the whole point of
        # remembering it. Print to PDF is only that default when it was the
        # last thing used, not merely because it is the first row.
        for wanted in (keep, prefs.last_printer(), default):
            if not wanted:
                continue
            idx = self.printer_combo.findData(wanted)
            if idx >= 0:
                self.printer_combo.setCurrentIndex(idx)
                break
        if self.printer_combo.currentData() is None:
            # A real queue when there is one, otherwise the PDF target.
            self.printer_combo.setCurrentIndex(1 if names else 0)
        self.printer_combo.blockSignals(False)

        self.printer_combo.currentIndexChanged.connect(self._on_printer_changed)
        # Only when the selection actually moved, and only if the user has not
        # already made a choice. A refresh that finds the same printer selected
        # has nothing to apply; one that finds the selected printer gone would
        # otherwise undo the paper size and sides the operator just picked.
        # _apply_queue_info has honoured _settings_touched all along — this is
        # the Qt half of the same rule.
        if (self.printer_combo.currentData() != was_selected
                and not self._settings_touched):
            self._on_printer_changed()

    # Fallback paper list used when printer reports no supported sizes
    @property
    def _FALLBACK_PAPERS(self):
        """Shown when the queue reports nothing to enumerate — which is every
        driverless press, including the one this came up on.

        The operator's own list, so a sheet added in Einstellungen can be named
        here too. It used to be five entries ending at A3, so the stock
        actually in the machine could not be picked at all.
        """
        from tools.paper import label, sizes
        return [(label(name), name) for name in sizes()]

    def _is_pdf_printer(self):
        return self.printer_combo.currentData() == PDF_PRINTER

    def _apply_pdf_target_limits(self):
        """Duplex, trays and copy count have nothing to do with a file.

        Acrobat greys them out for Adobe PDF. Leaving them live here would
        promise a two-sided PDF, which is not a thing this save produces.
        """
        if not self._is_pdf_printer():
            return
        self.copies_spin.setEnabled(False)
        self._collate_sorted.setEnabled(False)
        self._collate_grouped.setEnabled(False)
        self.duplex_check.setEnabled(False)
        self.duplex_edge_combo.setEnabled(False)
        self.source_combo.setEnabled(False)

    def _configure_pdf_printer(self):
        """Paper list for Print to PDF, with nothing that only a queue can do.

        "Wie im Drucker eingestellt" means each page keeps its own size —
        there is no queue whose default could be looked up. Picking A4 (or
        anything else) places the job on that sheet, the way Fit / Shrink /
        Feste Größe do for a real printer.
        """
        self._applying = True
        try:
            self._configure_pdf_printer_now()
        finally:
            self._applying = False
        self._settings_touched = False

    def _configure_pdf_printer_now(self):
        self.paper_combo.blockSignals(True)
        self.paper_combo.clear()
        self.paper_combo.addItem(tr("Wie im Drucker eingestellt"),
                                 PAPER_PRINTER_DEFAULT)
        for label, key in self._FALLBACK_PAPERS:
            self.paper_combo.addItem(label, key)
        self.paper_combo.addItem(tr("Benutzerdefiniert…"), self.PAPER_CUSTOM)
        self.paper_combo.blockSignals(False)
        self._hw_margin_mm = 0.0
        self.duplex_check.setChecked(False)
        self._apply_pdf_target_limits()
        self.source_combo.blockSignals(True)
        while self.source_combo.count() > 1:
            self.source_combo.removeItem(1)
        self.source_combo.setCurrentIndex(0)
        self.source_combo.blockSignals(False)
        self._source_keyword = None
        if not self._use_system_printer_defaults:
            self._restore_saved(PDF_PRINTER)
        # Restore may have ticked duplex from an old session. A file has
        # one side; don't show a checked box that does nothing.
        self.duplex_check.setChecked(False)
        self._apply_pdf_target_limits()
        self._sync_preview()

    def _ask_print_pdf_path(self):
        """Where Acrobat would open "Save PDF File As". None if cancelled."""
        from PyQt6.QtWidgets import QFileDialog
        base = os.path.splitext(os.path.basename(self.pdf_path or "dokument"))[0]
        path, _ = QFileDialog.getSaveFileName(
            self, tr("PDF speichern als"), base + ".pdf",
            tr("PDF Dateien (*.pdf)"))
        if not path:
            return None
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        return path

    def _on_printer_changed(self, index=None):
        """Load the selected printer. A combo change starts from system defaults."""
        if index is not None:
            self._use_system_printer_defaults = True
        self._queue_request = None
        self._set_duplex_defaults_loading(False)
        self._clear_printer_defaults_status()
        try:
            from PyQt6.QtPrintSupport import QPrinterInfo, QPrinter
            from PyQt6.QtGui import QPageSize

            printer_name = self.printer_combo.currentData()
            if printer_name == PDF_PRINTER:
                self._configure_pdf_printer()
                return
            # Coming back from Print to PDF, which had greyed these out.
            self.copies_spin.setEnabled(True)
            self._collate_sorted.setEnabled(True)
            self._collate_grouped.setEnabled(True)
            have_info = printer_name and printer_name not in ("lp", "none", PDF_PRINTER)
            info = QPrinterInfo.printerInfo(printer_name) if have_info else None
            valid = info is not None and not info.isNull()

            _qt_to_lp = {v: k for k, v in _qt_page_sizes().items()}

            # ── Paper sizes ───────────────────────────────────────────────────
            self.paper_combo.blockSignals(True)
            self.paper_combo.clear()

            # First, and selected by default: leave the paper alone. A press
            # with SRA3 loaded was being told "media=A4" on every job, because
            # this list had no way to say "the one that is already in there" —
            # and, for a driverless queue that reports no sizes at all, no way
            # to name SRA3 either. The colour control has worked this way all
            # along; the paper had no equivalent.
            # Not "Drucker-Standard": that reads as "look up the printer's
            # default size and send it", which is the thing this exists to
            # stop — and was, until recently, exactly what happened.
            self.paper_combo.addItem(tr("Wie im Drucker eingestellt"),
                                     PAPER_PRINTER_DEFAULT)

            populated = False
            if valid:
                try:
                    supported = info.supportedPageSizes()
                    if supported:
                        seen = set()
                        for ps in supported:
                            key = _qt_to_lp.get(ps.id(), ps.name())
                            mm = ps.size(QPageSize.Unit.Millimeter)
                            if paper_size_pt(key) is None and \
                                    mm.width() > 0 and mm.height() > 0:
                                from tools.printing.spool import custom_paper_key
                                key = custom_paper_key(round(mm.width(), 1),
                                                       round(mm.height(), 1))
                            if key in seen:
                                continue
                            seen.add(key)
                            label = f"{ps.name()}  ({mm.width():.0f} × {mm.height():.0f} mm)"
                            self.paper_combo.addItem(label, key)
                        populated = True
                except Exception:
                    logging.debug("printer reported no usable page sizes; "
                                  "falling back to the built-in list", exc_info=True)

            if not populated:
                for label, key in self._FALLBACK_PAPERS:
                    self.paper_combo.addItem(label, key)

            # Last: a size no list here has. A driverless press reports nothing
            # to enumerate, so without this there is no way to name the sheet
            # it is actually running.
            self.paper_combo.addItem(tr("Benutzerdefiniert…"), self.PAPER_CUSTOM)

            self.paper_combo.blockSignals(False)

            # ── Duplex ────────────────────────────────────────────────────────
            # Restore saved sides on open. After a switch the controls stay
            # hidden while the queue supplies its default; start from simplex
            # so a queue with no answer cannot inherit the previous setting.
            # Rebuilding the controls must not overwrite saved preferences.
            self.duplex_check.setEnabled(True)
            saved = ({} if self._use_system_printer_defaults
                     else prefs.for_printer(printer_name))
            self._applying = True
            try:
                self.duplex_check.setChecked(saved.get("duplex") is True)
                edge = "short" if saved.get("duplex_edge") == "short" else "long"
                self.duplex_edge_combo.setCurrentIndex(self.duplex_edge_combo.findData(edge))
            finally:
                self._applying = False
            # Explicitly sync the edge combo to the checkbox — setChecked() only
            # emits toggled() when the state actually changes, so an unchanged
            # (still-unchecked) checkbox would otherwise leave the combo stale.
            self.duplex_edge_combo.setEnabled(self.duplex_check.isChecked())

            # ── Color ─────────────────────────────────────────────────────────
            # Same lesson as duplex above: Qt's colour query is not to be trusted
            # on driverless/IPP queues. It reports defaultColorMode() ==
            # GrayScale for an EPSON ET-8500 and for both Xerox colour presses
            # here, and the old code turned that into "open in Graustufen" *and*
            # disabled the control — so a colour press printed monochrome and the
            # user could not switch it back.
            #
            # The control is therefore always enabled and always opens on
            # "Drucker-Standard", which sends no colour option at all. Nothing is
            # forced, nothing is destroyed, and the queue (or whoever picks the
            # settings downstream) decides. A mono-only printer is worth a hint,
            # never a lock.
            self.color_combo.setEnabled(True)
            self.color_combo.blockSignals(True)
            self.color_combo.setCurrentIndex(0)          # "Drucker-Standard"
            self.color_combo.blockSignals(False)

            # ── Hardware margins (determines "Fit Page" / "Shrink" behaviour) ──
            self._hw_margin_mm = 3.0  # safe default
            if valid:
                try:
                    tmp = QPrinter(info, QPrinter.PrinterMode.ScreenResolution)
                    layout    = tmp.pageLayout()
                    paper_r   = layout.fullRect(QPageLayout.Unit.Millimeter)
                    page_r    = layout.paintRect(QPageLayout.Unit.Millimeter)
                    margin = min(
                        abs(page_r.left()    - paper_r.left()),
                        abs(page_r.top()     - paper_r.top()),
                        abs(paper_r.right()  - page_r.right()),
                        abs(paper_r.bottom() - page_r.bottom()),
                    )
                    self._hw_margin_mm = max(0.0, margin)
                except Exception:
                    logging.warning("Hardware margin detection failed", exc_info=True)

            self._sync_preview()
            # Everything above was the dialog setting itself up, not the user.
            self._settings_touched = False
            self._duplex_touched = False

            # The cached answer can apply synchronously, including saved
            # preferences. Load it after building the destination's controls.
            self._load_queue_info(printer_name)

        except Exception:
            logging.warning("Printer capability query failed", exc_info=True)

    def comments_forms_mode(self):
        """Acrobat Comments & Forms choice, as the spooler names it."""
        return self.comments_combo.currentData() or DOCUMENT

    def _sync_preview(self):
        """Push current dialog settings into the preview widget."""
        if _is_gone(self) or _is_gone(self._preview):
            return
        # Booklet uses a landscape spread. Size can only choose sheet axes
        # when paper is known; otherwise the queue or source owns them.
        self._sync_orientation_controls()
        if self.booklet_from.value() > self.booklet_to.value():
            target = (self.booklet_from if self.sender() is self.booklet_to
                      else self.booklet_to)
            target.blockSignals(True)
            target.setValue(self.booklet_to.value() if target is self.booklet_from
                            else self.booklet_from.value())
            target.blockSignals(False)
        self._preview.update_settings(
            scale_idx  = self._scale_index(),
            scale_pct  = self.scale_pct.value(),
            paper_key  = (self._job_paper() if self.handling == "size"
                          else self._imposition_paper()),
            orient_idx = self.orient_idx,
            margin_mm  = 0.0 if self._is_pdf_printer() else self._hw_margin_mm,
            comments_forms = self.comments_forms_mode(),
            handling = self.handling,
            handling_opts = self._handling_opts(),
            physical = not self._is_pdf_printer(),
        )

    def _sync_orientation_controls(self):
        paper = (self._job_paper() if self.handling == "size"
                 else self._imposition_paper())
        enabled = self.handling != "booklet" and paper_size_pt(paper) is not None
        for button in self._orient_btns:
            button.setEnabled(enabled)

    def _detect_pdf_paper(self):
        """Auto-select the paper size that best matches the PDF's first page."""
        try:
            from pypdf import PdfReader
            reader = PdfReader(self.pdf_path, strict=False)
            if not reader.pages:
                return
            from tools.pagebox import displayed_size
            # The page on screen. The MediaBox is the sheet Acrobat cropped
            # away, so matching paper from it selected the old size.
            pw, ph = displayed_size(reader.pages[0])
            if pw > ph:             # normalise to portrait for comparison
                pw, ph = ph, pw
            best_key, best_diff = None, float("inf")
            from tools.paper import sizes as _paper_sizes
            for key, (w, h) in _paper_sizes().items():
                diff = abs(pw - w) + abs(ph - h)
                if diff < best_diff and diff < 15:   # 15 pt ≈ 5 mm tolerance
                    best_diff, best_key = diff, key
            if best_key:
                idx = self.paper_combo.findData(best_key)
                if idx >= 0:
                    self.paper_combo.setCurrentIndex(idx)
                    self._sync_preview()
        except Exception:
            logging.debug("could not guess the paper size from the PDF",
                          exc_info=True)

    def _get_pages(self):
        """Returns list of page indices to print, or None on validation error."""
        n = len(self.model.order)
        if self.radio_all.isChecked():
            return self._ordered_pages(list(range(n)))
        elif self.radio_current.isChecked():
            cur = self._current_page_pos()
            if cur is None:
                # Never quietly substitute page 1 for the page the user is
                # looking at — that prints the wrong sheet and says nothing.
                self.status_lbl.setText(tr(
                    "Aktuelle Seite kann nicht ermittelt werden — bitte "
                    "»Alle Seiten« oder einen Bereich waehlen."))
                return None
            return self._ordered_pages([cur])
        else:
            text = self.range_edit.text().strip()
            if not text:
                # The operator chose "range" and gave none. Printing the whole
                # file from there is the surprise this replaces: ask for the
                # range, the way an unresolvable "Aktuelle" is refused above.
                self.status_lbl.setText(tr(
                    "Bitte einen Seitenbereich eingeben (z. B. 1-3, 5)."))
                return None
            pages = []
            try:
                for part in text.split(","):
                    part = part.strip()
                    if not part:
                        continue
                    if "-" in part:
                        a, b = part.split("-", 1)
                        lo, hi = int(a.strip()), int(b.strip())
                        if lo < 1 or hi > n or lo > hi:
                            raise ValueError()
                        pages.extend(range(lo - 1, hi))
                    else:
                        p = int(part)
                        if p < 1 or p > n:
                            raise ValueError()
                        pages.append(p - 1)
            except ValueError:
                self.status_lbl.setText(
                    tr("Ungültiger Seitenbereich — bitte Zahlen zwischen 1 und {n} eingeben.").format(n=n))
                return None
            pages = [p for p in sorted(set(pages)) if 0 <= p < n]
            if not pages:
                self.status_lbl.setText(
                    tr("Kein gültiger Seitenbereich für {n}-seitige Datei.").format(n=n))
                return None
            return self._ordered_pages(pages)


    def _on_preview_availability(self, ready):
        self._preview_ready = bool(ready)
        button = getattr(self, "print_btn", None)
        if button is not None and not _is_gone(button):
            button.setEnabled(self._preview_ready and not self._printing)

    def _set_printing(self, busy):
        """Disable/re-enable controls while a print job is in progress."""
        self._printing = bool(busy)
        for w in [self.printer_combo, self.copies_spin,
                  self.paper_combo,
                  self.paper_w_mm, self.paper_h_mm,
                  self.color_combo,
                  self._collate_sorted, self._collate_grouped,
                  self.duplex_check, self.duplex_edge_combo,
                  self.source_combo, self.comments_combo,
                  self.radio_all, self.radio_current, self.radio_range,
                  self.range_edit, self.reverse_check, self.bitmap_check,
                  self.scale_fit, self.scale_fixed, self.scale_shrink,
                  self.scale_pct, self.by_page_size_check,
                  self.poster_pct, self.poster_overlap,
                  self.poster_cutmarks, self.poster_labels,
                  self.nup_count, self.nup_order,
                  self.nup_border, self.nup_rotate,
                  self.booklet_side, self.booklet_bind,
                  self.booklet_from, self.booklet_to, self.booklet_rotate]:
            w.setEnabled(not busy)
        for btn in self.findChildren(QPushButton):
            btn.setEnabled(not busy)
        # The edge selector is only usable while duplex is on — re-sync it to
        # the checkbox after a job so it doesn't stay enabled when duplex is off.
        if not busy:
            self.duplex_edge_combo.setEnabled(self.duplex_check.isChecked())
            # Likewise the tray: a queue that offers no choice of one must not
            # come back from a job with an empty combo suddenly enabled.
            self.source_combo.setEnabled(self.source_combo.count() > 1)
            self.bitmap_dpi.setEnabled(self.bitmap_check.isChecked())
            self.range_edit.setEnabled(self.radio_range.isChecked())
            self._sync_scale_pct()
            self._apply_pdf_target_limits()
            self._sync_orientation_controls()
            self._preview._update_nav_label()
        self._on_preview_availability(self._preview.ready_for_print())

    def _do_print(self):
        pages_to_print = self._get_pages()
        if pages_to_print is None:
            return
        if not pages_to_print:
            self.status_lbl.setText(tr("Keine Seiten ausgewählt."))
            return

        printer_name = self.printer_combo.currentData()
        if printer_name == "none":
            self.status_lbl.setText(tr("Kein Drucker verfügbar."))
            return
        if self._use_system_printer_defaults and self._queue_request is not None:
            self.status_lbl.setText(tr(_LOADING_PRINTER_DEFAULTS))
            return
        if not self._validate_imposition_paper():
            return
        if not self._preview.ready_for_print():
            self.status_lbl.setText(tr(
                "Die Vorschau ist noch nicht bereit. Bitte warten, bis alle "
                "Seiteninformationen geladen sind, oder den angezeigten Fehler "
                "beheben."))
            return

        # Before the save dialog: an encrypted file is refused whatever the
        # target, and making the operator pick a destination for a job that
        # cannot run is a dialog for nothing.
        try:
            from tools.pdf_access import is_locked
            if is_locked(self.pdf_path):
                self.status_lbl.setText(
                    tr("Fehler: PDF ist passwortgeschützt — "
                       "bitte zuerst entsperren."))
                return
        except Exception:
            logging.debug("could not check whether the PDF is encrypted; "
                          "letting the print attempt report it", exc_info=True)

        save_pdf = None
        if printer_name == PDF_PRINTER:
            # Asked here, on the GUI thread, before any of the job starts.
            # Cancelling the save dialog must not spool anything.
            save_pdf = self._ask_print_pdf_path()
            if not save_pdf:
                return
            self._pdf_dest = save_pdf

        copies    = self.copies_spin.value()
        color_mode = self.color_combo.currentData() or "auto"
        collate   = self.collate
        duplex    = self.duplex_check.isChecked()
        duplex_edge = self.duplex_edge_combo.currentData() or "long"
        choice = self.source_combo.currentData()         # None = printer default
        paper_source = (self._source_keyword, choice) if choice else None
        scale_idx  = self._scale_index()
        scale_pct  = self.scale_pct.value()
        paper_key  = self._job_paper()
        orient_idx = self.orient_idx

        n = len(pages_to_print)
        self.status_lbl.setText(
            tr("Sende {n} Seite(n) an »{name}«…").format(
                n=n, name=self.printer_combo.currentText()))
        self._set_printing(True)

        # Keep job progress visible while the second bar follows the current page.
        self._progress = _ProgressPopup(self, self._cancel_print_job)
        self._progress.setWindowTitle(tr("Drucken"))
        self._progress.setWindowModality(Qt.WindowModality.WindowModal)
        self._progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        progress_layout = QVBoxLayout(self._progress)
        self._progress_label = QLabel(tr("Druckauftrag wird vorbereitet…"))
        self._progress_label.setWordWrap(True)
        progress_layout.addWidget(self._progress_label)
        self._job_progress = QProgressBar()
        self._job_progress.setAccessibleName(tr("Fortschritt des Druckauftrags"))
        self._job_progress.setFormat(tr("Druckauftrag: %p%"))
        self._job_progress.setValue(0)
        progress_layout.addWidget(self._job_progress)
        self._page_progress = QProgressBar()
        self._page_progress.setRange(0, 0)
        self._page_progress.setAccessibleName(tr("Fortschritt der aktuellen Seite"))
        self._page_progress.setFormat(tr("Aktuelle Seite: %v/%m Schritte"))
        progress_layout.addWidget(self._page_progress)
        # A job used to be uncancellable once it had started: the popup is
        # window-modal without a close button, and the disabled dialog stayed
        # until the job ended on its own — minutes on a large Ghostscript job.
        # Abbrechen stops the job and clears the busy state, and the popup's
        # Esc does the same (see _ProgressPopup); a cancelled job delivers no
        # result, so nothing else would.
        progress_buttons = QHBoxLayout()
        progress_buttons.addStretch()
        self._progress_cancel = QPushButton(tr("Abbrechen"))
        self._progress_cancel.clicked.connect(self._cancel_print_job)
        progress_buttons.addWidget(self._progress_cancel)
        progress_layout.addLayout(progress_buttons)
        self._progress.setMinimumWidth(420)
        self._progress.show()

        # ── Query printer DPI on GUI thread — QPrinter must not be used from ──
        # ── background threads (Qt constraint).                               ──
        try:
            from PyQt6.QtPrintSupport import QPrinter, QPrinterInfo
            if (printer_name and printer_name not in
                    ("lp", "none", PDF_PRINTER)):
                _pi = QPrinterInfo.printerInfo(printer_name)
                _qp = (QPrinter(_pi, QPrinter.PrinterMode.HighResolution)
                       if not _pi.isNull()
                       else QPrinter(QPrinter.PrinterMode.HighResolution))
            else:
                _qp = QPrinter(QPrinter.PrinterMode.HighResolution)
            qt_dpi = _qp.resolution()
            del _qp
        except Exception:
            qt_dpi = 600   # laser-printer safe default
        as_bitmap = self.prints_as_bitmap()
        qt_dpi = self._raster_dpi(qt_dpi)
        hw_margin_mm = 0.0 if save_pdf else self._hw_margin_mm
        comments_forms = self.comments_forms_mode()
        handling = self.handling
        handling_opts = self._handling_opts()
        poster_paper_key = self._imposition_paper()
        poster_label = os.path.basename(self.pdf_path)

        import shutil, weakref
        self_ref = weakref.ref(self)

        imposed_pages = False
        self._print_cancelled = False   # a new job; the last cancel is spent
        self._print_reporter = None

        def _bg(job):
            nonlocal imposed_pages

            def _report(msg):
                # A stopped job says nothing more: the Abbrechen handler has
                # already put "abgebrochen" on the status line, and a late
                # Ghostscript report must not overwrite it. The check is per
                # job, not on the dialog, so a cancel spent on an old job can
                # neither silence nor un-silence the next one.
                if job.cancelled:
                    return
                obj = self_ref()
                if obj is not None and not _is_gone(obj):
                    try:
                        obj._print_status.emit(msg)   # queued to the GUI thread
                    except RuntimeError:
                        pass

            def _report_page(update):
                _report(replace(update, sheet=imposed_pages))

            reporter = _JobReporter(job, _report)
            self._print_reporter = reporter
            errors = []
            # Pages the subset step could not read. For an imposed job they
            # never reach the sheet — the sheet count of the result cannot
            # carry them — so they travel alongside the result instead.
            imposed_skipped = []
            print_path = self.pdf_path
            print_model = self.model
            print_pages = pages_to_print
            print_scale = scale_idx
            print_pct = scale_pct
            print_paper = paper_key
            print_orient = orient_idx
            print_comments = comments_forms
            work = []

            try:
                if handling in ("poster", "nup", "booklet"):
                    # Subset + Comments & Forms first, then impose. Other
                    # imposed jobs stay fixed at 100 %; a physical Poster is
                    # fitted once to the printer's printable area below.
                    import tempfile
                    from pypdf import PdfReader
                    from tools.printing.content import prepare_print_pdf
                    from tools.printing.handling import (
                        build_booklet_pdf, build_nup_pdf, build_poster_pdf, sheet_size,
                        poster_label_prefix, poster_sheet_sizes)
                    from tools.pagebox import displayed_size
                    from tools.printing.spool import write_subset_pdf
                    from tools.viewer.model import PageModel

                    if job.cancelled:
                        return      # stopped before any temp file existed
                    fd, sub = tempfile.mkstemp(suffix="_psub.pdf"); os.close(fd)
                    fd, prep = tempfile.mkstemp(suffix="_pprep.pdf"); os.close(fd)
                    fd, imposed = tempfile.mkstemp(suffix="_imposed.pdf"); os.close(fd)
                    work.extend((sub, prep, imposed))
                    # The subset's unreadable pages never reach the sheet;
                    # the result's own page count cannot carry them (it
                    # counts sheets), so they ride along as imposed_skipped.
                    imposed_skipped = write_subset_pdf(
                        self.pdf_path, self.model, pages_to_print, sub,
                        page_progress=_report_page, progress=reporter)
                    if job.cancelled:
                        return      # the finally below unlinks the temp files
                    prepare_print_pdf(sub, prep, comments_forms, progress=reporter)
                    reporter.check()
                    tile_src = prep
                    poster_page_labels = [
                        poster_label_prefix(self.model, pos, self.pdf_path)
                        for pos in pages_to_print if pos + 1 not in imposed_skipped]
                    pts = paper_size_pt(poster_paper_key)
                    page_paper_pts = None
                    output_pts = None
                    if pts:
                        with PdfReader(tile_src, strict=False) as reader:
                            sizes = [displayed_size(page) for page in reader.pages]
                        physical = not bool(save_pdf)
                        if handling == "poster":
                            page_paper_pts = poster_sheet_sizes(
                                pts, orient_idx, sizes, physical=physical,
                                tile_pct=handling_opts.get("tile_pct", 200),
                                overlap_mm=handling_opts.get("overlap_mm", 3))
                            output_pts = page_paper_pts[0]
                            if any(size != output_pts for size in page_paper_pts[1:]):
                                output_pts = None
                        else:
                            pts = sheet_size(
                                pts, orient_idx, sizes, handling, physical=physical)
                            output_pts = pts
                    _report(tr("Druckbögen werden aufgebaut…"))
                    if handling == "poster":
                        n_out = build_poster_pdf(
                            tile_src, None, pts,
                            handling_opts.get("tile_pct", 200),
                            handling_opts.get("overlap_mm", 3),
                            handling_opts.get("cut_marks", True),
                            handling_opts.get("labels", False),
                            imposed, label_name=poster_label,
                            page_labels=poster_page_labels,
                            page_paper_pts=page_paper_pts, progress=reporter)
                        _report(tr("Poster: {n} Kachel(n)…").format(n=n_out))
                    elif handling == "nup":
                        n_out = build_nup_pdf(
                            tile_src, None, pts,
                            handling_opts.get("count") or 4,
                            handling_opts.get("order") or "h",
                            handling_opts.get("border", True),
                            handling_opts.get("nup_rotate", True),
                            imposed, progress=reporter)
                        _report(tr("Mehrere: {n} Bogen…").format(n=n_out))
                    else:
                        n_out = build_booklet_pdf(
                            tile_src, None, pts,
                            handling_opts.get("bind") or "left",
                            handling_opts.get("side") or "both",
                            handling_opts.get("sheet_from") or 1,
                            handling_opts.get("sheet_to") or 0,
                            handling_opts.get("booklet_rotate", True),
                            imposed, progress=reporter)
                        _report(tr("Broschüre: {n} Bogen…").format(n=n_out))
                    imposed_pages = True
                    print_path = imposed
                    print_model = PageModel(n_out)
                    print_pages = list(range(n_out))
                    print_scale = (0 if handling == "poster" and not save_pdf else 1)
                    print_pct = 100
                    print_paper = poster_paper_key or paper_key
                    # The imposed pages already contain the selected print
                    # content. Applying "fields only" again erases it all.
                    print_comments = DOCUMENT
                    if output_pts:
                        print_orient = 2 if output_pts[0] > output_pts[1] else 1
                    else:
                        # The imposed file owns its geometry. A mixed-size
                        # poster can have landscape and portrait tiles.
                        print_orient = 0
                elif paper_size_pt(paper_key) is None:
                    print_orient = 0

                if job.cancelled:
                    return          # the finally below unlinks the temp files

                # ── Print to PDF (Acrobat's Adobe PDF) ───────────────────────────
                # The file is the job. No lp, no queue scaling afterwards, so
                # Fit and Shrink are baked in by build_print_pdf. One copy:
                # copies and duplex are not properties of a PDF.
                if save_pdf:
                    try:
                        from tools.printing.spool import (
                            build_print_pdf, write_raster_pdf)
                        if as_bitmap:
                            rendered_files = []

                            def on_page(item):
                                rendered_files.append(_stage_raster_item(item, work))

                            _rendered, skipped = prerender_for_qt(
                                print_path, print_model, print_pages,
                                color_mode, print_scale, print_orient,
                                print_paper, qt_dpi, hw_margin_mm, reporter,
                                scale_pct=print_pct,
                                comments_forms=print_comments,
                                page_progress=_report_page, on_page=on_page)
                            kept = [p for p in print_pages if p + 1 not in skipped]
                            write_raster_pdf(
                                rendered_files, save_pdf, qt_dpi, pages=kept,
                                page_progress=_report_page, report=reporter)
                        else:
                            _report(tr("PDF wird geschrieben…"))
                            skipped = build_print_pdf(
                                print_path, print_model, print_pages, save_pdf,
                                color_mode=color_mode, scale_idx=print_scale,
                                scale_pct=print_pct, paper_key=print_paper,
                                orient_idx=print_orient,
                                comments_forms=print_comments, report=reporter,
                                page_progress=_report_page)
                        obj = self_ref()
                        if obj is not None and not job.cancelled and not _is_gone(obj):
                            obj._print_finished.emit(print_pages, copies, skipped,
                                                     imposed_skipped)
                    except Exception as e:
                        logging.exception("print to pdf failed")
                        obj = self_ref()
                        if obj is not None and not job.cancelled and not _is_gone(obj):
                            obj._print_failed.emit(
                                tr("Druckfehler:") + "\n" + str(e))
                    return

                # ── Primary: Ghostscript + lp/CUPS ───────────────────────────────
                # Skipped entirely for "Als Bitmap": Ghostscript re-interprets the
                # PDF and resolves its fonts a second time, which is the one thing
                # this option exists to avoid. Going through it and rasterising
                # afterwards would print the substitution, not the preview.
                if shutil.which("lp") and not as_bitmap:
                    if job.cancelled:
                        return      # the finally below unlinks the temp files
                    try:
                        skipped = print_via_gs(print_path, print_model,
                            print_pages, copies, color_mode, collate, duplex,
                            duplex_edge, printer_name, print_scale,
                            print_paper, print_orient, reporter,
                            paper_source=paper_source, scale_pct=print_pct,
                            comments_forms=print_comments, hw_margin_mm=hw_margin_mm,
                            page_progress=_report_page)
                        obj = self_ref()
                        if obj is not None and not job.cancelled and not _is_gone(obj):
                            obj._print_finished.emit(print_pages, copies, skipped,
                                                     imposed_skipped)
                        return
                    except PrintContentError:
                        raise  # Retrying with Qt would use the same print preparation.
                    except Exception as e:
                        if job.cancelled:
                            return
                        errors.append(f"GS/lp: {e}")
                        if reporter.handoff_started:
                            obj = self_ref()
                            if obj is not None and not _is_gone(obj):
                                obj._print_failed.emit(tr(
                                    "Druckfehler: Die Übergabe an den Drucker "
                                    "ist nicht bestätigt. Bitte die Druckerwarteschlange "
                                    "prüfen, bevor der Auftrag erneut gesendet wird.\n") + str(e))
                            return
                        _report(tr("GS-Pfad fehlgeschlagen — Versuche Qt-Fallback…"))

                # ── Fallback: Qt rasteriser ───────────────────────────────────────
                # Pre-render pages in background (pdfium, no QPrinter); draw on GUI thread.
                if job.cancelled:
                    return          # the finally below unlinks the temp files
                try:
                    rendered_files = []

                    def on_page(item):
                        rendered_files.append(_stage_raster_item(item, work))

                    _rendered, skipped = prerender_for_qt(
                        print_path, print_model, print_pages,
                        color_mode, print_scale, print_orient,
                        print_paper, qt_dpi, hw_margin_mm, reporter,
                        scale_pct=print_pct,
                        comments_forms=print_comments, physical=True,
                        page_progress=_report_page, on_page=on_page)
                except Exception as e:
                    if job.cancelled:
                        return
                    errors.append(f"Qt render: {e}")
                    msg = tr("Druckfehler:") + "\n" + "\n".join(errors)
                    obj = self_ref()
                    if obj is not None and not _is_gone(obj):
                        obj._print_failed.emit(msg)
                    return

                import threading
                qt_done = threading.Event()
                obj = self_ref()
                if obj is not None and not job.cancelled and not _is_gone(obj):
                    obj._print_qt_send.emit((
                        rendered_files, skipped, print_pages, copies, color_mode,
                        collate, duplex, duplex_edge, printer_name, print_paper,
                        print_orient, qt_dpi, imposed_skipped, reporter, qt_done))
                    while not qt_done.wait(0.2):
                        obj = self_ref()
                        if obj is None or _is_gone(obj):
                            break
            except Exception as e:
                logging.exception("print preparation failed")
                obj = self_ref()
                if obj is not None and not job.cancelled and not _is_gone(obj):
                    obj._print_failed.emit(tr("Druckfehler:") + "\n" + str(e))
            finally:
                from tools.ghostscript import unlink as _unlink
                _unlink(*work)

        from tools.jobs import submit
        self._print_job = submit(_bg, owner=self, name="print-job")

    def _on_print_status(self, update):
        if self._print_cancelled:
            return          # a cancelled job's late progress must not
                            # overwrite the "abgebrochen" status line
        if isinstance(update, PageProgress):
            title = tr("Bogen {page} ({position}/{total})") if update.sheet else tr(
                "Seite {page} ({position}/{total})")
            title = title.format(page=update.page, position=update.position, total=update.total)
            msg = f"{title} — {update.stage}"
        else:
            msg = update
        self.status_lbl.setText(msg)
        if self._progress is None:
            return

        self._progress_label.setText(msg)
        if isinstance(update, PageProgress) and update.steps:
            self._page_progress.setRange(0, update.steps)
            self._page_progress.setValue(update.completed)
        else:
            self._page_progress.setRange(0, 0)
        if isinstance(update, PageProgress):
            start, end = {"collect": (0, 20), "layout": (25, 45),
                          "normalize": (45, 80), "render": (45, 80),
                          "output": (80, 95)}[update.phase]
            finished = update.position - 1 + update.completed / max(1, update.steps)
            pct = start + int((end - start) * finished / update.total)
            self._job_progress.setValue(max(self._job_progress.value(), pct))
        elif update == tr("Sende an Drucker…"):
            self._job_progress.setValue(95)
        # Repaint also during synchronous Qt drawing on the GUI thread.
        # Avoid pumping events in the middle of a native printer call.
        self._progress.repaint()
        self._page_progress.repaint()

    def _close_progress(self):
        if self._progress is not None:
            self._progress.close()
            self._progress.deleteLater()
            self._progress = None

    def _cancel_print_job(self):
        """Cancel before handoff, or explain why handoff can no longer be stopped."""
        reporter = getattr(self, "_print_reporter", None)
        if reporter is not None:
            if not reporter.cancel():
                self.status_lbl.setText(tr(
                    "Der Druckauftrag wird bereits übergeben und kann nicht "
                    "mehr abgebrochen werden."))
                return
        elif self._print_job is not None:
            self._print_job.cancel()
        self._print_cancelled = True
        self._close_progress()
        self._set_printing(False)
        self.status_lbl.setText(tr("Druckauftrag abgebrochen."))

    def _on_print_failed(self, msg):
        if self._print_cancelled:
            return          # the cancel handler owns the dialog now
        self._close_progress()
        self.status_lbl.setText(msg)
        self._set_printing(False)   # keep the dialog open so the user can retry

    def _finish(self, pages, copies, skipped, dropped=None):
        # A cancelled job delivers no result; this guard is for the race
        # where the result was queued before the cancel landed. The cancel
        # handler has already restored the dialog — a late finish must not
        # overwrite its status line or close the dialog the operator wants
        # to retry from.
        if self._print_cancelled:
            return
        # Remember how this was printed, so the next document opens on it.
        # Here rather than at the moment of sending: settings that ended in an
        # error are not the ones to come back to.
        try:
            prefs.remember(self.printer_combo.currentData(),
                           self._current_settings())
        except Exception:
            logging.debug("print: could not remember the settings", exc_info=True)

        # Count what was actually sent, not what was asked for: a page that
        # could not be read was already dropped from the job, so reporting the
        # requested figure told the operator more sheets were coming than the
        # printer had been given — while listing the skipped pages in the same
        # breath.
        sent  = max(0, len(pages) - len(skipped or []))
        imposed = self.handling in ("poster", "nup", "booklet")
        duplex = self.duplex_check.isChecked() and not self._is_pdf_printer()
        impressions = sent * copies
        if duplex and self.collate:
            total = ((sent + 1) // 2) * copies
        elif duplex:
            total = sent * ((copies + 1) // 2)
        else:
            total = sent * copies
        unit = tr("Bogen") if imposed else tr("Seite(n)")
        if self._is_pdf_printer():
            if imposed:
                msg = tr("PDF gespeichert ({pages} Bogen): {path}").format(
                    pages=sent, path=getattr(self, "_pdf_dest", ""))
            else:
                msg = tr("PDF gespeichert ({pages} Seite(n)): {path}").format(
                    pages=sent, path=getattr(self, "_pdf_dest", ""))
        elif duplex:
            msg = tr(
                "Druckauftrag gesendet: {impressions} Druckseiten auf {total} "
                "Blatt ({pages} {unit} × {copies} Kopie(n), beidseitig).").format(
                    impressions=impressions, total=total, pages=sent,
                    unit=unit, copies=copies)
        else:
            msg = tr(
                "Druckauftrag gesendet: {pages} {unit} × {copies} Kopie(n) "
                "= {total} Blatt.").format(
                    pages=sent, unit=unit, copies=copies, total=total)
        if skipped:
            msg += tr("  (Übersprungen: S. {skipped})").format(skipped=skipped)
        if dropped:
            # An imposed job cannot carry its unreadable pages in the sheet
            # count: they never reached the sheet, and `skipped` counts
            # against the pages this result is about — sheets, for an imposed
            # job — so folding source positions into it would corrupt the
            # count above. They travel beside it and are named beside it.
            msg += tr("  (Nicht lesbar, nicht gedruckt: S. {dropped})").format(
                dropped=dropped)
        self.status_lbl.setText(msg)
        if self._progress is not None:
            self._progress_label.setText(
                tr("Fertig — PDF gespeichert.") if self._is_pdf_printer()
                else tr("Fertig — an Drucker gesendet."))
            self._job_progress.setValue(100)
            self._page_progress.hide()
        # Briefly show 100 %, then close the popup AND the print dialog.
        QTimer.singleShot(600, self._after_print_close)

    def _after_print_close(self):
        self._close_progress()
        self.accept()




    def _qt_send_to_printer(self, rendered, skipped, pages, copies, color_mode,
                             collate, duplex, duplex_edge, printer_name,
                             paper_key, orient_idx, render_dpi=None,
                             dropped=None, reporter=None, qt_done=None):
        """Draw pre-rendered images to QPrinter.  MUST run on the GUI thread."""
        if _is_gone(self):
            if qt_done is not None:
                qt_done.set()
            return
        if self._print_cancelled:
            if qt_done is not None:
                qt_done.set()
            return          # the operator stopped this job; sending now would
                            # put on paper what Abbrechen just took back
        from PyQt6.QtPrintSupport import QPrinter, QPrinterInfo
        from PyQt6.QtGui import QPageSize        # QPainter is a module import
        from PIL import Image

        try:
            printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            if printer_name and printer_name not in ("lp", "none"):
                info = QPrinterInfo.printerInfo(printer_name)
                if not info.isNull():
                    printer = QPrinter(info, QPrinter.PrinterMode.HighResolution)

            # The pages were rasterised for a device of this many dots per
            # inch, and are about to be drawn a dot to a pixel — so the device
            # has to agree, or they land at the wrong size.
            #
            # It used to agree by accident: the resolution was read off a
            # HighResolution QPrinter and handed to the rasteriser, so both
            # ends were the printer's own number. "Als Bitmap" is the first
            # thing that chooses a different one, and 300 dpi of pixels drawn
            # on a 1200 dpi device came out at a quarter size in a corner of
            # the sheet.
            if render_dpi:
                printer.setResolution(int(render_dpi))

            printer.setCopyCount(copies)
            printer.setCollateCopies(collate)
            # Set it either way: leaving it alone means the printer's own
            # default decides, so a queue defaulted to duplex ignored the box
            # being unticked. Same bug as the lp path, same fix.
            printer.setDuplex(
                (QPrinter.DuplexMode.DuplexShortSide if duplex_edge == "short"
                 else QPrinter.DuplexMode.DuplexLongSide) if duplex
                else QPrinter.DuplexMode.DuplexNone)
            # Qt's per-printer colour default is unreliable for CUPS queues:
            # a colour press can be reported as GrayScale. The raster is RGB;
            # accepting Qt's guess here is what made "Als Bitmap" turn it
            # black and white even with "Drucker-Standard" selected. Honour a
            # real monochrome queue default when CUPS reports one; otherwise
            # preserve the colour pixels. Explicit Graustufen still wins.
            defaults = _QUEUE_INFO_CACHE.get(printer_name, {}).get("defaults", {})
            qt_color = (defaults.get("color_mode", "color")
                        if color_mode == "auto" else color_mode)
            if qt_color == "mono":
                printer.setColorMode(QPrinter.ColorMode.GrayScale)
            else:
                printer.setColorMode(QPrinter.ColorMode.Color)

            sheet = paper_size_pt(paper_key)
            if sheet is not None:
                printer.setPageSize(QPageSize(QSizeF(*sorted(sheet)), QPageSize.Unit.Point))
            if sheet is not None:
                # The raster already encodes the selected logical orientation
                # in portrait feed coordinates.
                printer.setPageOrientation(QPageLayout.Orientation.Portrait)
            elif orient_idx == 1:
                printer.setPageOrientation(QPageLayout.Orientation.Portrait)
            elif orient_idx == 2:
                printer.setPageOrientation(QPageLayout.Orientation.Landscape)
            elif rendered:
                # QPainter.begin starts the first page. Setting orientation
                # afterwards is too late for some backends, even if later
                # pages honour setPageOrientation before newPage.
                printer.setPageOrientation(rendered[0][1])

            painter = QPainter()
            if reporter is not None:
                reporter.begin_handoff()
            if not painter.begin(printer):
                raise RuntimeError(tr("QPainter konnte nicht gestartet werden."))
            try:
                first = True
                kept = [p for p in pages if p + 1 not in skipped]
                for i, (pil, page_orient, _target_w, _target_h) in enumerate(rendered):
                    stage = "Seite wird an den Drucker übergeben…"
                    page_update(self._on_print_status, "output", kept, i, stage, steps=0,
                                sheet=self.handling != "size")
                    if sheet is None and orient_idx == 0 and not first:
                        printer.setPageOrientation(page_orient)
                    if not first:
                        printer.newPage()
                    first = False

                    loaded = isinstance(pil, (str, os.PathLike))
                    if loaded:
                        with Image.open(pil) as src:
                            pil = src.copy()
                    try:
                        pm = pil_to_qpixmap(pil)
                    finally:
                        if loaded:
                            pil.close()
                    # The device's real margins can differ from the preview
                    # estimate, especially after changing orientation. Fixed
                    # oversize pages must crop equally on both sides.
                    layout = printer.pageLayout()
                    area = (layout.fullRectPixels(printer.resolution()) if printer.fullPage()
                            else layout.paintRectPixels(printer.resolution()))
                    cx = (area.width() - pm.width()) // 2
                    cy = (area.height() - pm.height()) // 2
                    painter.drawPixmap(cx, cy, pm)
                    page_update(self._on_print_status, "output", kept, i, stage, 1,
                                sheet=self.handling != "size")
                self._on_print_status(tr("Sende an Drucker…"))
            finally:
                painter.end()

            self._finish(pages, copies, skipped, dropped)

        except Exception as e:
            self._on_print_failed(tr("Qt-Druckfehler: {e}").format(e=e))
        finally:
            if qt_done is not None:
                qt_done.set()
