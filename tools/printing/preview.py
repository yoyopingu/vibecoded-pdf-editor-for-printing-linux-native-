"""
The page preview beside the print dialog.

Draws the sheet as the printer will produce it: the selected paper, the margins,
the scale, and the page itself rendered into that. It renders off the GUI thread
and takes its settings from the dialog through update_settings.
"""
from html import escape
import math
import logging
import os
import tempfile
import weakref
from PIL.ImageQt import ImageQt
from PyQt6 import sip
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel
from PyQt6.QtCore import Qt, pyqtSignal, QRectF, QTimer, QLineF
from PyQt6.QtGui import QPixmap, QColor, QPainter, QPen, QTransform
from tools.i18n import tr
from tools.jobs import Cancelled, submit
from tools.pdf_access import submit_with_unlocked_sources
from tools.render.document_cache import PDFIUM_LOCK as _pdfium_lock
from tools.theme import _TV
from tools.render.document_cache import open_document as _open_pdf
from tools.ghostscript import unlink
from tools.printing.content import DOCUMENT, prepare_print_page
from tools.render.placeholder import paint_page_number, source_page_index
from tools.printing.handling import (
    preview_sheets, size_orientation, cut_mark_geometry, _tile_id, nup_grid)
from tools.pagebox import displayed_size, MM_TO_PT


class _PrintPreview(QWidget):
    """Left-side print preview panel — mirrors Acrobat's layout preview."""

    availability_changed = pyqtSignal(bool)

    def __init__(self, pdf_path, model, parent=None):
        super().__init__(parent)
        self._sources = {}
        self._geometry_positions = None
        self._sizes = {}
        self._geometry_pending = False
        self._geometry_errors = {}
        self._render_errors = {}
        self._available = None
        self._images = {}
        self._render_targets = {}
        self._layout_cache = None
        self._pdf_path  = pdf_path
        self._model     = model
        # Subset of page positions (into model.order) the preview walks through.
        # Mirrors the dialog's page selection (all / current / range).
        self._pages     = list(range(len(model.order)))
        self._current   = 0        # source page in Size and Poster; output sheet otherwise
        self._render_token = 0     # bumped each render; stale deliveries dropped
        self._render_job = None
        self._pixmap    = None      # source for Size and Poster
        self._placeholder_index = None
        self._page_w_pt = 595.0     # PDF page dimensions in points
        self._page_h_pt = 842.0
        # Settings mirrored from the dialog
        self._margin_mm  = 3.0
        self._scale_idx  = 2        # default: Shrink to Printable Area
        self._scale_pct  = 100      # what "Originalgrösse" is a % of
        self._paper_key  = "A4"
        self._orient_idx = 0        # 0=auto, 1=portrait, 2=landscape
        self._physical = False
        self._comments_forms = DOCUMENT
        self._handling = "size"
        self._handling_opts = {}
        self.setObjectName("printPreviewPanel")
        self.setFixedWidth(316)
        # Nav arrows match the concept `.icon` (28×24, no filled chrome).
        # objectName stays iconBtn so they keep the global type, but the
        # panel sheet drops the filled border the rest of the app wants.
        self.setStyleSheet(
            f"QWidget#printPreviewPanel{{background:{_TV['sidebar_bg']};}}"
            f"QPushButton#iconBtn{{background:transparent;color:{_TV['dim']};"
            f"border:none;border-radius:4px;padding:0;"
            f"min-width:28px;max-width:28px;width:28px;"
            f"min-height:24px;max-height:24px;height:24px;"
            f"font-size:13px;}}"
            f"QPushButton#iconBtn:hover{{background:{_TV['hover']};"
            f"color:{_TV['text']};}}"
            f"QPushButton#iconBtn:disabled{{background:transparent;"
            f"color:{_TV['vdim']};}}")

        lyt = QVBoxLayout(self)
        lyt.setContentsMargins(18, 22, 18, 14)
        lyt.setSpacing(4)

        # Keep the existing pixmap visible during a drag. Request a sharper
        # raster once resizing settles, in physical pixels on HiDPI screens.
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(90)
        self._resize_timer.timeout.connect(self._refresh_resolution)

        self._canvas = QLabel()
        self._canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._canvas.setMinimumHeight(240)
        lyt.addWidget(self._canvas, 1)

        # One caption under the sheet (concept `#meta`). Clip warning shares
        # this line rather than sitting on a second label of its own.
        self._info_lbl = QLabel("")
        self._info_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._info_lbl.setWordWrap(True)
        self._info_lbl.setStyleSheet(
            f"font-size:11px;color:{_TV['dim']};background:transparent;")
        lyt.addWidget(self._info_lbl)

        # Page navigation
        nav = QHBoxLayout()
        nav.setSpacing(4)
        # iconBtn, not secondaryBtn: the latter's padding is 6px by 14px with a
        # 28px minimum height, which on a button fixed at 28x28 pushes the glyph
        # clean outside the box — the two page buttons rendered as empty
        # rectangles. The same mistake is written up at QPushButton#iconBtn in
        # tools/shell/style.py and again beside the zoom buttons in
        # tools/panels/_shared.py; this was the third place with it.
        self._prev_btn = QPushButton("◀")
        self._prev_btn.setFixedSize(28, 24)
        self._prev_btn.setObjectName("iconBtn")
        self._prev_btn.clicked.connect(self._prev_page)
        self._page_lbl = QLabel(tr("Seite 1 / 1"))
        self._page_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._page_lbl.setWordWrap(True)
        self._page_lbl.setMinimumWidth(88)
        self._page_lbl.setStyleSheet(
            f"font-size:11px;color:{_TV['dim']};background:transparent;")
        self._next_btn = QPushButton("▶")
        self._next_btn.setFixedSize(28, 24)
        self._next_btn.setObjectName("iconBtn")
        self._next_btn.clicked.connect(self._next_page)
        # Together, centred under the sheet. The stretch used to be on the
        # label, which pushed the two buttons out to opposite ends of the
        # sidebar — a pair of controls that belong beside the page number,
        # sitting as far apart as the panel allowed.
        nav.addStretch()
        nav.addWidget(self._prev_btn)
        nav.addWidget(self._page_lbl)
        nav.addWidget(self._next_btn)
        nav.addStretch()
        lyt.addLayout(nav)

        self._render_page()

    # ── Public API called by PrintDialog ──────────────────────────────────────

    def _paper_size(self):
        from tools.printing.spool import paper_size_pt
        return paper_size_pt(self._paper_key)

    def ready_for_print(self):
        """Whether every selected page has real, usable preview geometry."""
        if not self._pages or self._geometry_pending:
            return False
        if self._handling != "size" and self._paper_size() is None:
            return False
        for pos in self._pages:
            if pos not in self._sizes or pos in self._geometry_errors \
                    or pos in self._render_errors:
                return False
        return True

    def _update_availability(self):
        ready = self.ready_for_print()
        if ready != self._available:
            self._available = ready
            self.availability_changed.emit(ready)

    def update_settings(self, scale_idx, paper_key, orient_idx, margin_mm,
                        scale_pct=100, comments_forms=DOCUMENT,
                        handling="size", handling_opts=None, physical=False):
        comments_forms = comments_forms or DOCUMENT
        content_changed = self._comments_forms != comments_forms
        handling = handling or "size"
        opts = dict(handling_opts or {})
        mode_changed = (self._handling != handling or
                        self._handling_opts != opts)
        changed = (self._scale_idx  != scale_idx  or
                   self._scale_pct  != scale_pct  or
                   self._paper_key  != paper_key  or
                   self._orient_idx != orient_idx or
                   self._physical   != physical or
                   self._margin_mm  != margin_mm)
        if self._handling != handling:
            self._current = 0
        self._scale_idx  = scale_idx
        self._scale_pct  = scale_pct
        self._paper_key  = paper_key
        self._orient_idx = orient_idx
        self._physical = physical
        self._margin_mm  = margin_mm
        self._comments_forms = comments_forms
        self._handling = handling
        self._handling_opts = opts
        if changed or mode_changed:
            self._layout_cache = None
        if content_changed:
            self._images.clear()
            self._render_errors.clear()
            # Comments & Forms changes what is *on* the page, so the bitmap
            # has to be made again. Paper and scale only change how that
            # bitmap is placed on the sheet.
            self._render_page()
        elif changed or mode_changed:
            n = self._nav_count()
            if self._current >= n:
                self._current = max(0, n - 1)
            self._render_page()
        self._update_availability()

    def set_margin_mm(self, mm):
        self.update_settings(self._scale_idx, self._paper_key,
                             self._orient_idx, mm, self._scale_pct,
                             self._comments_forms, self._handling, self._handling_opts,
                             physical=self._physical)

    # ── Internal ──────────────────────────────────────────────────────────────

    def set_pages(self, positions):
        """Restrict the preview to a subset of page positions (the print
        selection: all / current page / range). Jumps to the first page of the
        new selection."""
        positions = list(positions) if positions else list(range(len(self._model.order)))
        if positions == self._pages:
            return
        self._pages   = positions
        self._layout_cache = None
        self._current = 0
        self._render_page()
        self._update_availability()

    def _prev_page(self):
        if self._current > 0:
            self._current -= 1
            self._render_page()

    def _next_page(self):
        if self._current < self._nav_count() - 1:
            self._current += 1
            self._render_page()

    def wheelEvent(self, e):
        """The wheel flips pages, the way the arrows do.

        The preview is the part of the dialog the operator watches while a
        job is set up. Scrolling follows source pages in Size and Poster
        and output sheets in Multiple and Booklet. At the ends the arrows
        are disabled and the wheel does nothing.
        """
        dy = e.angleDelta().y()
        if dy == 0:
            dy = e.pixelDelta().y()   # some touchpads send pixels only
        if dy < 0:
            self._next_page()
        elif dy > 0:
            self._prev_page()
        e.accept()

    def _sheets(self):
        # A bitmap delivery reuses the layout. Poster stores just one grid
        # per selected page, even when the grid contains many tiles.
        if self._layout_cache is None:
            if self._handling != "size" and self._paper_size() is None:
                self._layout_cache = []
            elif any(pos not in self._sizes or pos in self._geometry_errors
                     for pos in self._pages):
                self._layout_cache = []
            else:
                sizes = [self._sizes[pos] for pos in self._pages]
                self._layout_cache = preview_sheets(
                    sizes, self._paper_size(), self._orient_idx,
                    self._handling, self._handling_opts,
                    physical=self._physical)
        return self._layout_cache

    def _nav_count(self):
        if self._handling == "size":
            return len(self._pages)
        return len(self._sheets())

    def _update_nav_label(self):
        count = self._nav_count()
        if count <= 0:
            self._page_lbl.setText("—")
            self._prev_btn.setEnabled(False)
            self._next_btn.setEnabled(False)
            return
        if self._current >= count:
            self._current = count - 1
        i = self._current + 1
        h = self._handling
        if h in ("nup", "booklet"):
            self._page_lbl.setText(
                tr("Bogen {p0} / {p1}").format(p0=i, p1=count))
        else:
            n = len(self._pages)
            total = len(self._model.order)
            pos = self._pages[self._current] if self._pages else 0
            if n == total:
                self._page_lbl.setText(
                    tr('Seite {p0} / {p1}').format(p0=pos + 1, p1=total))
            else:
                self._page_lbl.setText(
                    tr('Seite {p0}   ({p1} / {p2} ausgewählt)').format(
                        p0=pos + 1, p1=self._current + 1, p2=n))
        self._prev_btn.setEnabled(self._current > 0)
        self._next_btn.setEnabled(self._current < count - 1)

    def cancel_pending(self):
        self._resize_timer.stop()
        if self._render_job is not None:
            self._render_job.cancel()
            self._render_job = None
        self._render_token += 1
        self._geometry_pending = False
        self._geometry_positions = None
        self._render_targets = {}

    def _source_targets(self):
        width = max(1, self._canvas.width() - 14)
        height = max(1, self._canvas.height() - 14)
        dpr = self._canvas.devicePixelRatioF()

        def target(long_edge):
            # Supersample text and hairlines, with bounded page pixmaps.
            # Round up so a small resize can reuse the previous raster.
            return max(256, min(2048, 128 * math.ceil(2 * dpr * long_edge / 128)))

        if self._handling == "size":
            return {self._pages[self._current]: target(max(width, height))}
        layout = self._sheets()[self._current]
        sw, sh = layout.size
        scale = min(width / sw, height / sh)
        if self._handling == "poster":
            return {self._pages[self._current]: target(max(layout.artwork) * scale)}
        return {self._pages[slot.page]: target(max(slot.rect[2:4]) * scale)
                for slot in layout.slots}

    def _refresh_resolution(self):
        if not self._render_targets or not self._pages or self._geometry_pending:
            self._redraw()
            return
        if self._handling != "size" and not self._sheets():
            return
        targets = self._source_targets()
        if any(size > self._render_targets.get(pos, 0) for pos, size in targets.items()):
            self._render_page()
        else:
            self._redraw()

    def _render_page(self):
        # Geometry belongs to the page selection. Changing the scale, paper
        # or orientation while it loads must not make us read it all again.
        if self._geometry_pending and self._geometry_positions is self._pages:
            self._update_nav_label()
            self._redraw()
            self._update_availability()
            return
        self.cancel_pending()
        token = self._render_token
        self._current = min(self._current, max(0, self._nav_count() - 1))
        self._update_nav_label()
        if not self._pages or (self._handling != "size" and self._paper_size() is None):
            self._pixmap = None
            self._redraw()
            self._update_availability()
            return

        missing_geometry = {}
        for pos in self._pages:
            if pos in self._sizes or pos in self._geometry_errors:
                continue
            try:
                uid = self._model.order[pos]
                path, orig = self._model.page_source(uid, self._pdf_path)
                missing_geometry[pos] = path, orig, self._model.get_rotation(uid)
            except Exception as exc:
                self._geometry_errors[pos] = str(exc)
                logging.exception("print preview: could not resolve page %s", pos + 1)

        self_ref = weakref.ref(self)
        if missing_geometry:
            # Geometry needs no rasterisation. Open each source just once,
            # even if the selection uses several of its pages.
            def geometry(job):
                from contextlib import ExitStack
                from pypdf import PdfReader
                sizes, errors, readers, source_errors = {}, {}, {}, {}
                with ExitStack() as stack:
                    for pos, (path, orig, rot) in missing_geometry.items():
                        if job.cancelled:
                            return
                        try:
                            if path not in readers and path not in source_errors:
                                try:
                                    readers[path] = stack.enter_context(PdfReader(path, strict=False))
                                except Exception as exc:
                                    source_errors[path] = str(exc)
                            if path in source_errors:
                                errors[pos] = source_errors[path]
                            else:
                                sizes[pos] = displayed_size(readers[path].pages[orig], rot)
                        except Exception as exc:
                            errors[pos] = str(exc)
                            logging.exception("print preview: geometry failed for page %s", pos + 1)
                return sizes, errors

            def geometry_done(result):
                obj = self_ref()
                if obj is not None and not sip.isdeleted(obj) and token == obj._render_token:
                    sizes, errors = result
                    obj._sources.update({pos: missing_geometry[pos] for pos in sizes})
                    obj._on_geometry_done(token, sizes, errors)

            self._geometry_pending = True
            self._geometry_positions = self._pages
            self._render_job = submit_with_unlocked_sources(
                submit, geometry, (source[0] for source in missing_geometry.values()),
                owner=self, name="print-preview-geometry",
                on_done=geometry_done,
                on_error=lambda exc: geometry_done(({}, dict.fromkeys(missing_geometry, str(exc)))))
            self._pixmap = None
            self._redraw()
            self._update_availability()
            return

        if any(pos in self._geometry_errors or pos in self._render_errors
               for pos in self._pages):
            self._pixmap = None
            self._redraw()
            self._update_availability()
            return

        targets = self._source_targets()
        self._render_targets = targets
        first = self._pages[self._current] if self._handling in ("size", "poster") else self._pages[0]
        self._page_w_pt, self._page_h_pt = self._sizes[first]
        self._placeholder_index = self._sources[first][1]
        # Only the visible sources are retained. The screen viewer's cache
        # uses different annotation rules and cannot stand in for print.
        self._images = {pos: pm for pos, pm in self._images.items() if pos in targets}
        self._pixmap = self._images.get(first)
        self._redraw()
        missing = [pos for pos, size in targets.items() if pos not in self._images
                   or max(self._images[pos].width(), self._images[pos].height()) < size]
        comments_forms = self._comments_forms
        if not missing:
            self._update_availability()
            return

        sources = {pos: self._sources[pos] for pos in missing}

        def render_done(result):
            obj = self_ref()
            if obj is None or sip.isdeleted(obj):
                return
            pos, data, error = result
            if error is None:
                obj._on_sheet_render_done(token, pos, data)
            else:
                obj._on_sheet_render_failed(token, pos, error)

        def render(job):
            for pos in missing:
                if job.cancelled:
                    return
                src_path, orig, rot = sources[pos]
                prepared = None
                try:
                    fd, prepared = tempfile.mkstemp(suffix="_preview.pdf")
                    os.close(fd)
                    prepare_print_page(src_path, orig, prepared, comments_forms,
                                       progress=job)
                    if job.cancelled:
                        return
                    with _pdfium_lock:
                        doc = _open_pdf(prepared)
                        try:
                            page = doc[0]
                            try:
                                scale = targets[pos] / max(page.get_width(), page.get_height(), 1)
                                bm = page.render(scale=scale, optimize_mode="print")
                                try:
                                    pil = bm.to_pil().copy()
                                finally:
                                    bm.close()
                            finally:
                                page.close()
                        finally:
                            doc.close()
                    if rot:
                        pil = pil.rotate(-rot, expand=True)
                    # ImageQt wraps a Python-owned buffer. Give Qt its own
                    # copy before crossing the thread boundary.
                    job.emit_data((pos, ImageQt(pil).copy(), None))
                except Cancelled:
                    raise
                except Exception as exc:
                    logging.exception("print preview: source render failed")
                    job.emit_data((pos, None, str(exc)))
                finally:
                    unlink(prepared)

        self._render_job = submit_with_unlocked_sources(
            submit, render, (source[0] for source in sources.values()),
            owner=self, name="print-preview-render", on_data=render_done)
        self._update_availability()

    def _on_geometry_done(self, token, sizes, errors):
        if token != self._render_token:
            return
        self._geometry_pending = False
        self._sizes.update(sizes)
        for pos in sizes:
            self._geometry_errors.pop(pos, None)
        self._geometry_errors.update(errors)
        for pos in errors:
            self._sizes.pop(pos, None)
            self._images.pop(pos, None)
            self._sources.pop(pos, None)
        self._layout_cache = None
        self._render_page()
        self._update_availability()

    def _on_sheet_render_done(self, token, pos, data):
        if token != self._render_token:
            return
        pm = QPixmap.fromImage(data)
        if pm.isNull():
            self._on_sheet_render_failed(token, pos, tr("Bilddaten konnten nicht gelesen werden."))
            return
        self._images[pos] = pm
        self._render_errors.pop(pos, None)
        if self._handling in ("size", "poster") and pos == self._pages[self._current]:
            self._pixmap = pm
        self._redraw()
        self._update_availability()

    def _on_sheet_render_failed(self, token, pos, message):
        if token != self._render_token:
            return
        self._render_errors[pos] = message
        self._images.pop(pos, None)
        self._redraw()
        self._update_availability()

    def _size_orientation(self):
        from tools.printing.spool import paper_size_pt
        return size_orientation(paper_size_pt(self._paper_key), self._orient_idx,
                                (self._page_w_pt, self._page_h_pt),
                                physical=self._physical)

    def _paper_dims_mm(self):
        """(w_mm, h_mm) for the chosen paper, or None when there is no chosen
        paper to draw.

        The sizes come from the spooler's table rather than a second copy kept
        here. The copy had the same nine entries the spooler's used to, and the
        same answer of A4 for everything else — so choosing SRA3 drew an A4
        sheet in the preview while the job went out as SRA3.
        """
        size, _ = self._size_orientation()
        return tuple(v * 25.4 / 72.0 for v in size) if size else None

    def _show_message(self, text):
        cw = self._canvas.width()
        ch = self._canvas.height()
        pm = QPixmap(cw, ch)
        pm.fill(QColor(_TV['sidebar_bg']))
        p = QPainter(pm)
        try:
            p.setPen(QColor(_TV['text']))
            p.drawText(QRectF(12, 12, max(1, cw - 24), max(1, ch - 24)),
                       Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                       text)
        finally:
            p.end()
        self._canvas.setPixmap(pm)
        self._info_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._info_lbl.setText(text)

    def _redraw(self):
        cw = self._canvas.width()
        ch = self._canvas.height()
        if cw < 20 or ch < 20:
            return

        if self._handling != "size" and self._paper_size() is None:
            self._show_message(tr(
                "Für diese Anordnung wird ein bekanntes Papierformat benötigt. "
                "Bitte eine Papiergröße wählen."))
            return
        geometry_errors = [pos for pos in self._pages
                           if pos in self._geometry_errors]
        render_errors = [pos for pos in self._pages if pos in self._render_errors]
        if geometry_errors or render_errors:
            pos = (geometry_errors + render_errors)[0]
            message = (self._geometry_errors.get(pos)
                       or self._render_errors.get(pos) or "")
            self._show_message(tr(
                "Seite {page} kann nicht in der Vorschau dargestellt werden. "
                "Der Druck ist bis zur Klärung gesperrt. {error}").format(
                    page=pos + 1, error=message))
            return
        if self._geometry_pending or any(pos not in self._sizes
                                        for pos in self._pages):
            self._show_message(tr("Seiteninformationen werden geladen…"))
            return
        if self._handling != "size" and not self._sheets():
            self._show_message(tr("Für die ausgewählte Anordnung gibt es keine Blätter."))
            return

        if self._handling == "poster":
            self._redraw_poster(cw, ch)
            return

        page_w_mm = self._page_w_pt * 25.4 / 72.0
        page_h_mm = self._page_h_pt * 25.4 / 72.0
        pixmap = self._pixmap
        sheet_pt, turn = self._size_orientation()
        if self._handling == "size" and turn:
            page_w_mm, page_h_mm = page_h_mm, page_w_mm
            if pixmap is not None:
                pixmap = pixmap.transformed(QTransform().rotate(90))

        # No chosen paper means no sheet to draw the page against, and nothing
        # here knows what it will land on. Everything the sheet is used for —
        # the white rectangle, the dashed printable-area boundary, the fitting,
        # the warning about edges that will be cut — is a statement about a
        # sheet nobody picked, so none of it is drawn. The page is shown at its
        # own size, which is all that is actually known.
        sheet = tuple(v * 25.4 / 72.0 for v in sheet_pt) if sheet_pt else None
        if self._handling != "size" and self._pages:
            layouts = self._sheets()
            sheet = tuple(v * 25.4 / 72 for v in layouts[self._current].size)
        on_a_sheet = sheet is not None
        if on_a_sheet:
            paper_w_mm, paper_h_mm = sheet
            full_bleed = self._margin_mm < 0.5
        else:
            paper_w_mm, paper_h_mm = page_w_mm, page_h_mm
            full_bleed = True          # no margin is known, so none is marked
        m = self._margin_mm
        printable_w = paper_w_mm if full_bleed else max(1.0, paper_w_mm - 2*m)
        printable_h = paper_h_mm if full_bleed else max(1.0, paper_h_mm - 2*m)

        # Compute the scale factor that will actually be applied when printing
        scale_fit  = min(printable_w / max(page_w_mm, 0.001),
                         printable_h / max(page_h_mm, 0.001))
        if not on_a_sheet:
            # Fit and shrink both need a sheet to work against; the percentage
            # is the operator's own number and still means what it says.
            content_scale = (self._scale_pct / 100.0
                             if self._scale_idx == 1 else 1.0)
        elif self._scale_idx == 0:      # Fit
            content_scale = scale_fit
        elif self._scale_idx == 1:      # Originalgrösse, at the chosen %
            content_scale = self._scale_pct / 100.0
        else:                           # Shrink only
            content_scale = min(1.0, scale_fit)

        content_w_mm = page_w_mm * content_scale
        content_h_mm = page_h_mm * content_scale
        overflows = (content_w_mm > printable_w + 0.5 or
                     content_h_mm > printable_h + 0.5)
        # Overflowing the printable area only matters if something is actually
        # out there. Nearly every page has a white border wider than the 3.5 mm
        # a printer cannot reach, so warning on the geometry alone made the
        # preview go red for jobs that print perfectly — and a warning that
        # cries wolf on every file is one nobody reads on the file that
        # deserves it.
        will_clip = on_a_sheet and overflows and self._ink_outside(
            content_w_mm, content_h_mm, printable_w, printable_h, pixmap)

        # Map the paper rectangle into the canvas
        pad = 14
        s = min((cw - pad) / max(paper_w_mm, 1),
                (ch - pad) / max(paper_h_mm, 1))
        pw = int(paper_w_mm * s)
        ph = int(paper_h_mm * s)
        ox = (cw - pw) // 2
        oy = (ch - ph) // 2

        canvas_pm = self._canvas_pixmap(cw, ch)
        p = QPainter(canvas_pm)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        # The sheet — a drop shadow and white paper — only when there is a
        # sheet. Drawn for "leave it to the printer" it would be a picture of
        # a sheet of some size, and the size it would look like is the page's.
        if on_a_sheet:
            # Concept `.sheet` drop shadow: a 1 px edge plus a soft offset.
            p.fillRect(ox + 6, oy + 8, pw, ph, QColor(0, 0, 0, 40))
            p.fillRect(ox + 2, oy + 3, pw, ph, QColor(0, 0, 0, 50))
            p.fillRect(ox, oy, pw, ph, QColor(255, 255, 255))

        # Printable-area rect (where content can go)
        if full_bleed:
            pr = QRectF(ox, oy, pw, ph)
        else:
            mx = m * s
            my = m * s
            pr = QRectF(ox + mx, oy + my, pw - 2*mx, ph - 2*my)

        # Content rect — centred within the printable area
        cw_px = content_w_mm * s
        ch_px = content_h_mm * s
        cx = pr.x() + (pr.width()  - cw_px) / 2
        cy = pr.y() + (pr.height() - ch_px) / 2
        content_rect = QRectF(cx, cy, cw_px, ch_px)

        if self._handling != "size":
            self._draw_handling(p, QRectF(ox, oy, pw, ph), pr)
        else:
            # Draw page image into content_rect (clipped to printable_area if overflows)
            if pixmap and not pixmap.isNull():
                p.save()
                p.setClipRect(pr)           # clip to printable area
                p.drawPixmap(content_rect, pixmap, QRectF(pixmap.rect()))
                p.restore()
                # Mark what will be lost — outside the clip, which is where it is.
                # The tint used to be drawn inside it, so it landed on the printable
                # area instead of on the overhang: the whole visible page went red,
                # saying "this page is a problem" when what is true is "these edges
                # are".
                if will_clip:
                    clip_tint = QColor(220, 60, 60, 70)
                    left   = QRectF(cx, cy, max(0.0, pr.left() - cx), ch_px)
                    right  = QRectF(pr.right(), cy,
                                    max(0.0, cx + cw_px - pr.right()), ch_px)
                    top    = QRectF(cx, cy, cw_px, max(0.0, pr.top() - cy))
                    bottom = QRectF(cx, pr.bottom(), cw_px,
                                    max(0.0, cy + ch_px - pr.bottom()))
                    for band in (left, right, top, bottom):
                        if band.width() > 0.5 and band.height() > 0.5:
                            p.fillRect(band, clip_tint)
            else:
                # The sheet geometry is already known; identify its pending
                # source page without waiting for the raster worker.
                p.fillRect(content_rect, QColor(243, 245, 248))
                paint_page_number(p, content_rect, self._placeholder_index)

        # Margin indicator — dashed line showing the printable-area boundary.
        if on_a_sheet and not full_bleed:
            pen = QPen(QColor(180, 100, 100, 200), 1, Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.drawRect(pr.toRect())

        # Paper border, or — with no paper — the edge of the page itself, so
        # the pixmap does not float unbounded on the canvas.
        p.setPen(QPen(QColor(140, 140, 140), 1))
        if on_a_sheet:
            p.drawRect(ox, oy, pw - 1, ph - 1)
        else:
            p.drawRect(content_rect.toRect().adjusted(0, 0, -1, -1))

        p.end()
        self._canvas.setPixmap(canvas_pm)

        self._set_caption(on_a_sheet, will_clip, page_w_mm, page_h_mm,
                          paper_w_mm, paper_h_mm)

    def _canvas_pixmap(self, width, height):
        dpr = self._canvas.devicePixelRatioF()
        canvas = QPixmap(math.ceil(width * dpr), math.ceil(height * dpr))
        canvas.setDevicePixelRatio(dpr)
        canvas.fill(QColor(_TV["sidebar_bg"]))
        return canvas

    def _redraw_poster(self, width, height):
        layout = self._sheets()[self._current]
        full_w, full_h = layout.size
        scale = min((width - 14) / full_w, (height - 14) / full_h)
        w, h = full_w * scale, full_h * scale
        x, y = (width - w) / 2, (height - h) / 2
        bounds = QRectF(x, y, w, h)
        art_w, art_h = layout.artwork
        inset_x, inset_y = layout.artwork_offset
        artwork = QRectF(x + inset_x * scale, y + inset_y * scale,
                         art_w * scale, art_h * scale)

        canvas = self._canvas_pixmap(width, height)
        painter = QPainter(canvas)
        try:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.fillRect(bounds.translated(3, 4), QColor(0, 0, 0, 55))
            # The stock around the centered artwork remains visible.
            painter.fillRect(bounds, QColor(230, 234, 241))
            if self._pixmap is None:
                painter.fillRect(artwork, QColor(243, 245, 248))
                paint_page_number(painter, artwork, self._placeholder_index)
            else:
                painter.drawPixmap(artwork, self._pixmap, QRectF(self._pixmap.rect()))
            self._draw_poster_grid(painter, bounds, layout, scale)
        finally:
            painter.end()
        self._canvas.setPixmap(canvas)
        self._set_poster_caption(layout)

    def _draw_poster_grid(self, painter, bounds, layout, scale):
        paper_w, paper_h = (v * scale for v in layout.paper)
        dx, dy = (v * scale for v in layout.step)
        x, y = bounds.x(), bounds.y()
        colour = QColor(_TV["acc"])
        overlap = QColor(colour)
        overlap.setAlpha(70)
        painter.setClipRect(bounds)
        # Even extreme custom stock can generate millions of tiles. Lines
        # closer than two pixels merge on screen, so show the count below.
        lines = []
        if dx >= 2:
            for col in range(1, layout.columns):
                start, end = x + col * dx, x + (col - 1) * dx + paper_w
                painter.fillRect(QRectF(start, y, end - start, bounds.height()), overlap)
                lines.append(QLineF(start, y, start, bounds.bottom()))
        if dy >= 2:
            for row in range(1, layout.rows):
                start, end = y + row * dy, y + (row - 1) * dy + paper_h
                painter.fillRect(QRectF(x, start, bounds.width(), end - start), overlap)
                lines.append(QLineF(x, start, bounds.right(), start))
        if lines:
            # A light outline keeps the grid legible over dark artwork too.
            painter.setPen(QPen(QColor("white"), 3))
            painter.drawLines(lines)
            painter.setPen(QPen(colour, 1))
            painter.drawLines(lines)
        painter.setPen(QPen(QColor(92, 102, 120), 1))
        painter.drawRect(bounds.adjusted(0, 0, -0.5, -0.5))

        opts = self._handling_opts
        marks = opts.get("cut_marks") and min(dx, dy) >= 48
        labels = opts.get("labels") and dx >= 38 and dy >= 25
        if not (marks or labels):
            return
        painter.setPen(QPen(QColor(48, 57, 72), 1))
        for row in range(layout.rows):
            for col in range(layout.columns):
                left, top = x + col * dx, y + row * dy
                if marks:
                    for mx, my, sx, sy, lx, ly in cut_mark_geometry(*layout.paper):
                        mark_x, mark_y = left + mx * scale, top + my * scale
                        painter.drawLine(QLineF(mark_x, mark_y, mark_x + sx * lx * scale, mark_y))
                        painter.drawLine(QLineF(mark_x, mark_y, mark_x, mark_y + sy * ly * scale))
                if labels:
                    tag = _tile_id(row, col)
                    label = QRectF(left + 4, top + 4, painter.fontMetrics().horizontalAdvance(tag) + 8, 17)
                    painter.fillRect(label, QColor(255, 255, 255, 225))
                    painter.drawText(label, Qt.AlignmentFlag.AlignCenter, tag)

    def _set_poster_caption(self, layout):
        info = tr("Poster · {pct} % · {n} Blatt ({cols} × {rows})").format(
            pct=self._handling_opts.get("tile_pct", 200), n=layout.count,
            cols=layout.columns, rows=layout.rows)
        if self._handling_opts.get("overlap_mm"):
            pw, ph = (v / MM_TO_PT for v in layout.paper)
            dx, dy = (v / MM_TO_PT for v in layout.step)
            fit = 1.0
            if self._physical and self._margin_mm >= 0.5:
                fit = min(max(1.0, axis - 2 * self._margin_mm) / axis for axis in (pw, ph))
            ox, oy = (pw - dx) * fit, (ph - dy) * fit
            if abs(ox - oy) < 0.05:
                info += tr(" · Überlappung {ov} mm").format(ov=f"{ox:.2f}".rstrip("0").rstrip("."))
            else:
                info += tr(" · Überlappung {ox} × {oy} mm").format(
                    ox=f"{ox:.2f}".rstrip("0").rstrip("."),
                    oy=f"{oy:.2f}".rstrip("0").rstrip("."))
        self._info_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._info_lbl.setText(info)

    def _set_caption(self, on_a_sheet, will_clip, page_w_mm, page_h_mm,
                     paper_w_mm, paper_h_mm):
        h = self._handling
        opts = self._handling_opts
        if h == "nup":
            n = opts.get("count") or 4
            order = opts.get("order") or "h"
            order_lbl = {
                "h": tr("Horizontal"), "hr": tr("Horizontal umgekehrt"),
                "v": tr("Vertikal"), "vr": tr("Vertikal umgekehrt"),
            }.get(order, order)
            info = tr("{n} Seiten / Bogen · {order}").format(
                n=n, order=order_lbl)
            if opts.get("nup_rotate", True):
                layout = self._sheets()[self._current]
                if layout.grid != nup_grid(n):
                    cols, rows = layout.grid
                    info += tr(" · Raster {cols} × {rows}").format(cols=cols, rows=rows)
                rotated = sum(slot.rotate for slot in layout.slots)
                if rotated:
                    info += tr(" · Automatisch gedrehte Seiten: {n}").format(n=rotated)
                else:
                    info += tr(" · Keine Drehung erforderlich")
        elif h == "booklet":
            bind = tr("Links") if opts.get("bind") == "left" else tr("Rechts")
            info = tr("Broschüre · Bindung {bind}").format(bind=bind)
        else:
            if self._scale_idx == 0:
                scale_lbl = tr("Anpassen")
            elif self._scale_idx == 1:
                scale_lbl = f"{self._scale_pct:g} %"
            else:
                scale_lbl = tr("Verkleinern")
            if on_a_sheet:
                info = (f"{scale_lbl} · {self._paper_key}  ·  "
                        f"{page_w_mm:.0f}×{page_h_mm:.0f} mm  →  "
                        f"{paper_w_mm:.0f}×{paper_h_mm:.0f} mm")
            else:
                info = f"{scale_lbl} · " + tr(
                    "Papier wie im Drucker eingestellt")
            if will_clip:
                warn = tr("Inhalt wird beschnitten")
                self._info_lbl.setTextFormat(Qt.TextFormat.RichText)
                self._info_lbl.setText(
                    f'{escape(info)}  ·  <span style="color:{_TV["acc"]};'
                    f'font-weight:700">{warn}</span>')
                return
        if h != "size" and self._physical and self._margin_mm >= 0.5:
            info += tr(" · Druckbereich {margin:g} mm").format(
                margin=self._margin_mm)
        self._info_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._info_lbl.setText(info)

    def _draw_handling(self, p, sheet, clip=None):
        layouts = self._sheets()
        if not layouts:
            return
        layout = layouts[self._current]
        scale = sheet.width() / layout.size[0]
        p.save()
        p.setClipRect(clip if clip is not None else sheet)
        for slot in layout.slots:
            x, y, w, h = slot.rect
            rect = QRectF(sheet.x() + x * scale, sheet.y() + y * scale,
                          w * scale, h * scale)
            pos = self._pages[slot.page]
            image = self._images.get(pos)
            if image is None:
                p.fillRect(rect.intersected(sheet), QColor(243, 245, 248))
                paint_page_number(p, rect.intersected(sheet),
                                  source_page_index(self._model, pos, self._pdf_path))
            else:
                if slot.rotate:
                    image = image.transformed(QTransform().rotate(90))
                p.drawPixmap(rect, image, QRectF(image.rect()))
            if slot.border:
                x, y, w, h = slot.border
                pen = QPen(QColor(0, 0, 0), 0.4 * scale)
                pen.setCosmetic(False)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(QRectF(sheet.x() + x * scale, sheet.y() + y * scale,
                                 w * scale, h * scale))
        p.restore()

    def _ink_outside(self, content_w_mm, content_h_mm, printable_w, printable_h, pm=None):
        """Is there anything drawn in the part that will not print?

        The bands that fall outside the printable area are mapped back onto the
        rendered page and sampled. Anything appreciably darker than white counts
        as ink; a page whose overhang is blank paper is not clipped in any sense
        the operator cares about.

        Sampled on a grid rather than pixel by pixel — this runs on every change
        to the dialog, and a stray dot of colour large enough to matter on paper
        is many pixels across at preview resolution. Errs towards warning: if
        the page cannot be measured, say it clips.
        """
        if pm is None:
            pm = self._pixmap
        if pm is None or pm.isNull():
            return True
        try:
            img = pm.toImage()
            w, h = img.width(), img.height()
            if w < 4 or h < 4:
                return True
            # How much of the page, as a fraction of its own width and height,
            # sticks out past what the printer can reach. Symmetric: the content
            # is centred, so an overhang appears on both sides.
            over_x = max(0.0, (content_w_mm - printable_w) / 2.0 / max(content_w_mm, 1e-6))
            over_y = max(0.0, (content_h_mm - printable_h) / 2.0 / max(content_h_mm, 1e-6))
            band_x = int(w * over_x)
            band_y = int(h * over_y)
            step = max(1, min(w, h) // 120)
            WHITE = 246          # anything lighter than this is paper

            def dark(x0, x1, y0, y1):
                for y in range(max(0, y0), min(h, y1), step):
                    for x in range(max(0, x0), min(w, x1), step):
                        c = img.pixel(x, y)
                        if (c & 0xFF) < WHITE or ((c >> 8) & 0xFF) < WHITE \
                           or ((c >> 16) & 0xFF) < WHITE:
                            return True
                return False

            if band_x > 0 and (dark(0, band_x, 0, h) or dark(w - band_x, w, 0, h)):
                return True
            if band_y > 0 and (dark(0, w, 0, band_y) or dark(0, w, h - band_y, h)):
                return True
            return False
        except Exception:
            logging.debug("print preview: could not check the overhang",
                          exc_info=True)
            return True

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._redraw()
        self._resize_timer.start()

    def showEvent(self, e):
        super().showEvent(e)
        self._resize_timer.start()
