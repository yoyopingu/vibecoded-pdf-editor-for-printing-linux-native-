"""
Zuschneiden / Skalieren — trim or extend the page, fit it to a paper size,
and set cut marks. Shows the sheet it is about to produce.
"""
import os
import weakref
from tools.render.caches import _FullPageCache, cached_screen_page
from tools.render.queue import _ThumbSignals, _ThumbTask, _render_queue, _thumb_render_width
from tools.theme import INK, PAPER, _TV, _register_themed
from PyQt6.QtWidgets import QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QPushButton, QDoubleSpinBox, QComboBox, QGroupBox, QCheckBox, QSplitter, QRubberBand
from PyQt6.QtCore import Qt, QEvent, QRectF, QPointF
from PyQt6.QtGui import QPixmap, QPainter, QPen, QColor, QBrush, QUndoCommand, QUndoStack, QKeySequence
from PyQt6 import sip
from tools.app_state import AppState
from tools._base import BasePanel
from tools.i18n import tr
from tools.pagebox import apply_visible_transform, transform_rect
from tools.panels._shared import MM_TO_PT, PaperFormatSelector, _inherited_rotate, _visible_box, _visible_size, _mat_mul, _display_matrix, PreviewPane, PreviewPageBar
from tools.panels._cropmarks import _crop_mark_segments, _crop_marks_content_stream
from tools.panels._press_boxes import PressBoxes, write_press_boxes
from tools.render.placeholder import paint_page_number
from tools.render.region import cached_page_size_pt, page_size_pt
from tools.jobs import submit
from tools.viewer.box_overlay import paint_boxes


class _CropSettingsCommand(QUndoCommand):
    """A rectangle changes several controls, but is one undoable operation."""
    def __init__(self, panel, before, after):
        super().__init__(tr("Beschnittrechteck zeichnen"))
        self._panel = weakref.ref(panel)
        self._before, self._after = before, after

    def _restore(self, state):
        panel = self._panel()
        if panel is not None and not sip.isdeleted(panel):
            panel._restore_crop_settings(state)

    def undo(self):
        self._restore(self._before)

    def redo(self):
        self._restore(self._after)


class _CropRubberBand(QRubberBand):
    def paintEvent(self, _event):
        # Native rubber bands can disappear against white paper in light mode.
        # Use the app's accent for a visible border and transparent selection.
        colour = QColor(_TV['acc'])
        painter = QPainter(self)
        painter.setPen(QPen(colour, 1))
        colour.setAlpha(45)
        painter.setBrush(colour)
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))


# ══════════════════════════════════════════════════════════════════════════════
# CROP / RESIZE
# ══════════════════════════════════════════════════════════════════════════════
class CropResizePanel(BasePanel):
    TITLE         = "Zuschneiden / Skalieren"
    SUBTITLE      = ""
    RUN_LABEL     = "Ausfuehren"

    def __init__(self, parent=None):
        self._crop_geometry = None
        self._crop_drag = None
        self._crop_live_info = None
        self._crop_status_before = None
        self._preview_signals = _ThumbSignals()
        self._preview_signals.ready.connect(self._on_preview_image_ready)
        self._preview_gen = 0
        self._preview_task = None
        self._preview_task_key = None
        self._preview_meta_job = None
        self._preview_meta_key = None
        self._preview_meta_error = None
        super().__init__(parent)

    def _setup(self):
        self._preview_index = 0
        self._page_positions = []
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        splitter.addWidget(self.build_tool_sidebar())

        right_w = self.build_tool_right_panel()
        right_l = right_w.layout()

        # Shared preview pane — owns zoom controls, Ctrl+wheel, and the refresh
        # wiring (page change / new PDF / on show / on resize). This panel only
        # supplies the render callback below.
        self._pane = PreviewPane(
            lambda w, h, z: self._render_preview(w, h, z, async_load=True),
            page_step=self._step_preview_page)
        self._preview      = self._pane.label   # kept for _apply_theme()
        self._preview_info = self._pane.info
        self._crop_band = _CropRubberBand(QRubberBand.Shape.Rectangle, self._preview)
        self._preview.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._preview.installEventFilter(self)
        self._page_bar = PreviewPageBar('Seite')
        self._page_bar.valueChanged.connect(self._show_preview_page)
        self._page_status = QLabel()
        self._page_status.setObjectName('dimLabel')
        self._pane.add_navigation(self._page_bar, self._page_status)
        self._set_page_range([], 0)
        right_l.addWidget(self._pane)

        self._tool_splitter = splitter
        _register_themed(self)
        self._apply_theme()
        splitter.addWidget(right_w)
        splitter.setStretchFactor(0, 0); splitter.setStretchFactor(1, 1)
        splitter.setSizes([400, 800])
        outer.addWidget(splitter, 1)
        self._crop_undo = QUndoStack(self)
        self._crop_undo.setUndoLimit(50)
        self._crop_actions = []
        for action, key in ((self._crop_undo.createUndoAction(self, tr("Rueckgaengig")),
                             QKeySequence.StandardKey.Undo),
                            (self._crop_undo.createRedoAction(self, tr("Wiederholen")),
                             QKeySequence.StandardKey.Redo)):
            action.setShortcuts(QKeySequence.keyBindings(key))
            # Keep these keys within the crop tool. Text editors retain their
            # native ShortcutOverride, and hidden tools cannot steal grid undo.
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.setAutoRepeat(False)
            self.addAction(action)
            self._crop_actions.append(action)  # retain PyQt factory wrappers
        AppState.get().pdf_changed.connect(self._document_changed)

    def _update_preview(self):
        # Bridge for this panel's widget-value connections; the pane owns the
        # actual render flow and calls back into _render_preview().
        self._pane.refresh()

    def _document_changed(self, *_):
        self._crop_undo.clear()
        self._cancel_crop_drag()
        self._cancel_preview_work()
        self._cancel_geometry_read()
        self._preview_index = 0
        self._set_page_range([], 0)
        # PreviewPane receives the document signal before this panel resets
        # its navigation state.
        self._pane.refresh()

    def _preview_positions(self):
        model = AppState.get().page_model
        if model is None or not model.order:
            return []
        if self.apply_all.isChecked() or not model.selected:
            return list(range(len(model.order)))
        return [i for i, uid in enumerate(model.order) if uid in model.selected]

    def _set_page_range(self, positions, document_total):
        self._page_positions = positions
        self._preview_index = min(self._preview_index, max(0, len(positions) - 1))
        bar = self._page_bar
        was_blocked = bar.blockSignals(True)
        bar.setRange(0, max(0, len(positions) - 1))
        bar.setPageStep(1)
        bar.setValue(self._preview_index)
        bar.blockSignals(was_blocked)
        bar.setEnabled(len(positions) > 1)
        self._pane.set_page_total(len(positions))
        current = positions[self._preview_index] + 1 if positions else 0
        self._page_status.setText(tr('Seite {p0} / {p1}').format(
            p0=current, p1=document_total))

    def _show_preview_page(self, index):
        self._preview_index = index
        model = AppState.get().page_model
        self._set_page_range(self._page_positions,
                             len(model.order) if model is not None else 0)
        if (model is not None and not model.selected
                and not self.apply_all.isChecked() and self._page_positions):
            # With no explicit selection, the current page is also the page
            # the run will crop. Keep navigation and the output target aligned.
            state = AppState.get()
            page = self._page_positions[index]
            if state.current_page != page:
                state.current_page = page  # its signal refreshes the pane
                return
        self._pane.refresh()

    def _step_preview_page(self, direction):
        if self._page_positions:
            self._page_bar.setValue(max(0, min(len(self._page_positions) - 1,
                                             self._preview_index + direction)))

    def build_ui(self, layout):
        self._syncing = False
        self.press_mode = QCheckBox(tr("Drucklayout mit BleedBox und TrimBox"))
        layout.addWidget(self.press_mode)

        def mm():
            s = QDoubleSpinBox()
            s.setRange(-500, 500); s.setSuffix(" mm"); s.setDecimals(2)
            s.setFixedWidth(100)
            s.valueChanged.connect(self._update_preview)
            s.valueChanged.connect(self._sync_values)
            s.valueChanged.connect(self._manual_margin_edited)
            return s

        self.ct  = mm(); self.cb2 = mm()
        self.cl2 = mm(); self.cr  = mm()

        # ── DIN-Format Schnellauswahl ────────────────────────────────
        fmt_grp = QGroupBox(tr("CropBox – Papierformat"))
        fg = QVBoxLayout(fmt_grp); fg.setSpacing(4); fg.setContentsMargins(6,8,6,6)
        # Paper size, with the custom width x height row it brings with it.
        # Shared with N-Up so the two offer the same formats — see
        # PaperFormatSelector in tools/panels/_shared.py.
        self.fmt = PaperFormatSelector(before=[tr("— Kein —")])
        self.fmt.changed.connect(self._apply_format)
        fg.addWidget(self.fmt)

        # What the chosen format does: resize the page, or only add cut marks.
        self.fmt_action = QComboBox()
        self.fmt_action.addItems([tr("Auf Format zuschneiden / skalieren"),
                                  tr("Nur Schnittmarken setzen")])
        self.fmt_action.currentIndexChanged.connect(self._apply_format)
        fg.addWidget(self.fmt_action)
        layout.addWidget(fmt_grp)

        # ── Randfelder ───────────────────────────────────────────────
        crop_grp = QGroupBox(tr("Raender  [+ schneiden / - erweitern]"))
        cg = QVBoxLayout(crop_grp); cg.setSpacing(4); cg.setContentsMargins(6,8,6,6)
        self.draw_crop = QPushButton(tr("Beschnittrechteck zeichnen"))
        self.draw_crop.setCheckable(True)
        self.draw_crop.setObjectName("secondaryBtn")
        self.draw_crop.toggled.connect(self._toggle_draw_crop)
        cg.addWidget(self.draw_crop)
        draw_hint = QLabel(tr("Rechteck in der Vorschau ziehen. Esc bricht ab. Danach lassen sich die Raender genau einstellen."))
        draw_hint.setObjectName("dimLabel")
        draw_hint.setWordWrap(True)
        cg.addWidget(draw_hint)
        _rows = [(tr("Oben"), self.ct), (tr("Unten"), self.cb2),
                 (tr("Links"), self.cl2), (tr("Rechts"), self.cr)]
        # Width from the widest label, not a fixed 38px: that fit the German
        # "Unten" but clipped the English "Bottom" to "Bottor".
        _fm = self.fontMetrics()
        _lw = max(_fm.horizontalAdvance(t) for t, _ in _rows) + 8
        for lbl_txt, w in _rows:
            hl = QHBoxLayout(); hl.setSpacing(4)
            lb = QLabel(lbl_txt); lb.setFixedWidth(_lw)
            hl.addWidget(lb); hl.addWidget(w); hl.addStretch()
            cg.addLayout(hl)

        self.sync_cb = QCheckBox(tr("Alle gleich"))
        self.sync_cb.toggled.connect(self._on_sync_toggle)
        cg.addWidget(self.sync_cb)
        reset_btn = QPushButton(tr("Auf Null setzen"))
        reset_btn.setObjectName("secondaryBtn")
        reset_btn.clicked.connect(self._reset_values)
        cg.addWidget(reset_btn)
        layout.addWidget(crop_grp)

        # ── Skalieroptionen ──────────────────────────────────────────
        # There was no way to say "make this 80%". The tool could only scale as
        # a side effect of changing the page size — pick a Format, or type
        # millimetres into the four margin boxes — so the one control with
        # "skalieren" in its name did nothing at all on its own: the page came
        # out the size it went in, the preview did not move, and the run wrote
        # a copy of the original.
        scale_grp = QGroupBox(tr("Skalieren"))
        sg = QVBoxLayout(scale_grp); sg.setSpacing(4); sg.setContentsMargins(6, 8, 6, 6)

        pct_row = QHBoxLayout(); pct_row.setSpacing(4)
        pct_row.addWidget(QLabel(tr("Skalierung")))
        self.scale_pct = QDoubleSpinBox()
        self.scale_pct.setRange(5.0, 400.0); self.scale_pct.setDecimals(1)
        self.scale_pct.setSuffix(" %"); self.scale_pct.setValue(100.0)
        self.scale_pct.setSingleStep(5.0); self.scale_pct.setFixedWidth(100)
        self.scale_pct.valueChanged.connect(self._on_pct_edited)
        pct_row.addWidget(self.scale_pct); pct_row.addStretch()
        sg.addLayout(pct_row)
        self._pct_hint = QLabel(tr("Zeigt, wie gross die Seite durch Format und Raender wird. Eingabe skaliert die ganze Seite zentriert auf diesen Wert."))
        self._pct_hint.setObjectName("dimLabel"); self._pct_hint.setWordWrap(True)
        sg.addWidget(self._pct_hint)

        # Renamed from "Inhalt skalieren", which is what the percentage above
        # does. This one decides what happens to the content when the page size
        # changes for another reason: fit it into the new size, or leave it
        # where it is and let the new edges cut.
        self.scale_check = QCheckBox(tr("Inhalt in das neue Format einpassen"))
        self.scale_check.setChecked(False)
        self.scale_check.toggled.connect(self._update_preview)
        sg.addWidget(self.scale_check)

        self.keep_ratio = QCheckBox(tr("Proportionen beibehalten"))
        self.keep_ratio.setChecked(True)
        self.keep_ratio.toggled.connect(self._update_preview)
        sg.addWidget(self.keep_ratio)
        layout.addWidget(scale_grp)

        self._press_bleed = QGroupBox(tr("BleedBox – Motiv und Beschnitt"))
        bleed_form = QFormLayout(self._press_bleed)
        bleed_form.addRow(QLabel(tr("Abstände zur CropBox")))
        self._bleed_edges = self._edge_fields(bleed_form, 8)
        self._placement = QComboBox()
        for label, key in (
            (tr("Proportional einpassen"), "fit"),
            (tr("Proportional füllen und zuschneiden"), "fill"),
            (tr("Breite und Höhe getrennt skalieren"), "stretch"),
            (tr("Originalgröße, auf BleedBox zuschneiden"), "actual"),
        ):
            self._placement.addItem(label, key)
        bleed_form.addRow(tr("Motiv"), self._placement)
        self._offset_fields = (
            self._press_field(bleed_form, tr("Versatz rechts"), 0, -2000),
            self._press_field(bleed_form, tr("Versatz unten"), 0, -2000),
        )
        self._press_trim = QGroupBox(tr("TrimBox – Endformat"))
        trim_form = QFormLayout(self._press_trim)
        self._trim_format = PaperFormatSelector(before=[tr("Abstände zur BleedBox")])
        trim_form.addRow(self._trim_format)
        self._trim_edges = self._edge_fields(trim_form, 3)
        self._press_marks = QCheckBox(tr("Schnittmarken außerhalb der BleedBox"))
        trim_form.addRow(self._press_marks)
        layout.addWidget(self._press_bleed)
        layout.addWidget(self._press_trim)

        def mode_changed():
            active = self.press_mode.isChecked()
            self.fmt_action.setVisible(not active)
            scale_grp.setVisible(not active)
            self._press_bleed.setVisible(active)
            self._press_trim.setVisible(active)
            if self.fmt_action.currentIndex() == 1:
                self._apply_format()
            else:
                self._update_preview()

        self._press_bleed.hide()
        self._press_trim.hide()
        self.press_mode.toggled.connect(mode_changed)
        self._placement.currentIndexChanged.connect(self._update_preview)
        self._press_marks.toggled.connect(self._update_preview)
        self._trim_format.changed.connect(self._trim_format_changed)

        self.apply_all = QCheckBox(tr("Alle PDF-Seiten"))
        self.apply_all.setChecked(False)
        self.apply_all.toggled.connect(self._update_preview)
        layout.addWidget(self.apply_all)
        self._sel_info = QLabel("")
        self._sel_info.setObjectName("dimLabel")
        self._sel_info.setWordWrap(True)
        layout.addWidget(self._sel_info)

    def _press_field(self, layout, label, value, minimum=0):
        field = QDoubleSpinBox()
        field.setRange(minimum, 2000)
        field.setSuffix(" mm")
        field.setValue(value)
        field.setKeyboardTracking(False)
        layout.addRow(label, field)
        field.valueChanged.connect(self._update_preview)
        return field

    def _edge_fields(self, layout, default):
        return tuple(self._press_field(layout, tr(label), default)
                     for label in ("Links", "Oben", "Rechts", "Unten"))

    def _trim_format_changed(self):
        manual = self._trim_format.target_size_pt() is None
        for field in self._trim_edges:
            field.setEnabled(manual)
        self._update_preview()

    def _press_settings(self):
        if not self.press_mode.isChecked() or self.draw_crop.isChecked():
            return None

        def points(fields):
            return tuple(field.value() * MM_TO_PT for field in fields)

        return PressBoxes(points(self._bleed_edges), points(self._trim_edges),
                          self._placement.currentData(), points(self._offset_fields),
                          self._press_marks.isChecked(), self._trim_format.target_size_pt())

    def _cancel_crop_drag(self):
        if self._crop_status_before is not None:
            self._preview_info.setText(self._crop_status_before)
        self._crop_status_before = None
        self._crop_live_info = None
        self._crop_drag = None
        if hasattr(self, '_crop_band'):
            self._crop_band.hide()

    def _update_crop_drag(self, position):
        start, rect, pw, ph, *_ = self._crop_drag
        end = self._crop_point(position, rect)
        chosen = QRectF(start, end).normalized()
        self._crop_band.setGeometry(chosen.toAlignedRect())
        # Only arithmetic on cached geometry: no PDF reads, renders or preview
        # refreshes on mouse movement. Avoid relayout for unchanged readouts.
        width = chosen.width() * pw / rect.width() / MM_TO_PT
        height = chosen.height() * ph / rect.height() / MM_TO_PT
        self._crop_live_info = tr("Ausgabe: {p0:.1f} × {p1:.1f} mm").format(p0=width, p1=height)
        if self._preview_info.text() != self._crop_live_info:
            self._preview_info.setText(self._crop_live_info)

    def _crop_preview_info(self, info):
        if self._crop_drag is not None:
            # A cached render can arrive mid-drag. Keep the live readout while
            # retaining the newest ordinary status for cancellation.
            self._crop_status_before = info
            return self._crop_live_info or info
        return info

    def _toggle_draw_crop(self, checked):
        self._cancel_crop_drag()
        self._preview.setCursor(Qt.CursorShape.CrossCursor if checked
                                else Qt.CursorShape.ArrowCursor)
        if checked:
            self._preview.setFocus()
        self._pane.refresh()

    def _set_crop_geometry(self, pixmap, pw, ph, source, page_idx):
        rect = QRectF(0, 0, pixmap.width(), pixmap.height())
        if self._crop_drag is not None:
            screen_rect = rect.translated((self._preview.width() - pixmap.width()) // 2,
                                          (self._preview.height() - pixmap.height()) // 2)
            if self._crop_drag[1:] != (screen_rect, pw, ph, source, page_idx):
                # Zooming or navigating mid-drag changes the coordinate map.
                self._cancel_crop_drag()
        self._crop_geometry = (rect, pw, ph, source, page_idx)

    def _crop_point(self, position, rect):
        return QPointF(max(rect.left(), min(rect.right(), position.x())),
                       max(rect.top(), min(rect.bottom(), position.y())))

    def eventFilter(self, obj, event):
        if obj is getattr(self, '_preview', None):
            kind = event.type()
            if kind == QEvent.Type.Resize:
                self._cancel_crop_drag()
            if self.draw_crop.isChecked():
                if kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                    self.draw_crop.setChecked(False)
                    return True
                if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                    geometry = self._crop_geometry
                    if geometry is not None:
                        rect, pw, ph, source, page = geometry
                        pm = self._preview.pixmap()
                        rect = rect.translated((self._preview.width() - pm.width()) // 2,
                                               (self._preview.height() - pm.height()) // 2)
                        if rect.contains(event.position()):
                            start = self._crop_point(event.position(), rect)
                            self._crop_drag = (start, rect, pw, ph, source, page)
                            self._preview.setFocus()
                            self._crop_status_before = self._preview_info.text()
                            self._update_crop_drag(start)
                            self._crop_band.show()
                    return True
                if kind == QEvent.Type.MouseMove and self._crop_drag is not None:
                    self._update_crop_drag(event.position())
                    return True
                if kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                    drag = self._crop_drag
                    self._cancel_crop_drag()
                    if drag is not None and self._crop_geometry is not None:
                        start, rect, pw, ph, source, page = drag
                        # A page turn, reorder or rotation during the drag must
                        # never apply the old page's rectangle to the new one.
                        if (source, page) == self._crop_geometry[3:]:
                            end = self._crop_point(event.position(), rect)
                            chosen = QRectF(start, end).normalized()
                            if (chosen.width() >= 4 and chosen.height() >= 4
                                    and chosen.width() * pw / rect.width() >= 1
                                    and chosen.height() * ph / rect.height() >= 1):
                                self._apply_drawn_crop(chosen, rect, pw, ph)
                    return True
        return super().eventFilter(obj, event)

    def _apply_drawn_crop(self, chosen, rect, pw, ph):
        # Coordinates are on the visible, rotated source page, exactly like
        # manual margins. Reuse the export transform so CropBox offsets and
        # unsaved page-manager rotations follow the same path as typed crops.
        margins = ((chosen.top() - rect.top()) * ph / rect.height(),
                   (rect.bottom() - chosen.bottom()) * ph / rect.height(),
                   (chosen.left() - rect.left()) * pw / rect.width(),
                   (rect.right() - chosen.right()) * pw / rect.width())
        before = self._crop_settings()
        after = dict(before, margins=tuple(round(max(0.0, p / MM_TO_PT), 2) for p in margins),
                     equal=False, fit=False, format=0, action=0,
                     format_margins=None, pending=None)
        if self.press_mode.isChecked():
            after["placement"] = self._placement.findData("actual")
        if before != after:
            self._crop_undo.push(_CropSettingsCommand(self, before, after))
        else:
            self.draw_crop.setChecked(False)

    def _crop_settings(self):
        return dict(margins=self._margins_mm(), equal=self.sync_cb.isChecked(),
                    fit=self.scale_check.isChecked(), format=self.fmt.combo.currentIndex(),
                    action=self.fmt_action.currentIndex(), percent=self.scale_pct.value(),
                    placement=self._placement.currentIndex(),
                    format_margins=getattr(self, '_fmt_margins', None),
                    pending=getattr(self, '_pending_target', None))

    def _restore_crop_settings(self, state):
        # Block all related signals: undo must restore a single coherent state,
        # without equal margins or a late format read overwriting the rectangle.
        self._cancel_geometry_read()
        controls = [self.ct, self.cb2, self.cl2, self.cr, self.sync_cb,
                    self.scale_check, self.fmt_action, self.fmt.combo, self.scale_pct,
                    self._placement]
        blocked = [control.blockSignals(True) for control in controls]
        try:
            for field, mm in zip(controls[:4], state['margins']):
                field.setMaximum(max(field.maximum(), mm))
                field.setValue(mm)
            self.sync_cb.setChecked(state['equal'])
            self.scale_check.setChecked(state['fit'])
            self.fmt_action.setCurrentIndex(state['action'])
            self.fmt.combo.setCurrentIndex(state['format'])
            self.scale_pct.setValue(state['percent'])
            self._placement.setCurrentIndex(state['placement'])
            self._fmt_margins = state['format_margins']
            self._pending_target = state['pending']
        finally:
            for control, was_blocked in zip(controls, blocked):
                control.blockSignals(was_blocked)
        self.fmt._sync_custom_row()
        self.scale_pct.setEnabled(not self._marks_only())
        self._pct_hint.setEnabled(not self._marks_only())
        self._cancel_crop_drag()
        self.draw_crop.setChecked(False)
        pending = state['pending']
        if pending is not None:
            kind, value = pending
            if kind == 'size':
                self._set_margins_for_size(*value)
            else:
                self._on_pct_edited(value * 100)
        self._pane.refresh()

    def _apply_theme(self):
        t = _TV
        self.apply_split_view_theme()
        self._preview.setStyleSheet(f"background:{t['card_bg']};")
        self._tool_splitter.setStyleSheet(
            f"QSplitter::handle{{background:{t['splitter']};width:2px;}}")
        # The preview is a pixmap painted over that label, and it paints its own
        # backdrop from the palette. Restyling the label alone left the previous
        # theme's canvas sitting on top of the new one until something else
        # happened to trigger a render. refresh() no-ops while hidden.
        self._pane.refresh()

    def _cancel_preview_work(self):
        # The shared queue can still be drawing the previous tool after this
        # panel is hidden. Do not let that obsolete page delay the new view.
        self._preview_gen += 1
        if self._preview_task is not None:
            self._preview_task.cancel()
        self._preview_task = None
        self._preview_task_key = None
        if self._preview_meta_job is not None:
            self._preview_meta_job.cancel()
        self._preview_meta_job = None
        self._preview_meta_key = None
        self._preview_meta_error = None

    def hideEvent(self, event):
        self._cancel_crop_drag()
        self._cancel_preview_work()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._cancel_preview_work()
        self._cancel_geometry_read()
        super().closeEvent(event)

    def _on_sync_toggle(self, checked):
        if checked:
            val = max(self.ct.value(), self.cb2.value(),
                      self.cl2.value(), self.cr.value())
            self._syncing = True
            for w in [self.ct, self.cb2, self.cl2, self.cr]: w.setValue(val)
            self._syncing = False
            self._update_preview()

    def _reset_values(self):
        self._syncing = True
        for w in [self.ct, self.cb2, self.cl2, self.cr]: w.setValue(0.0)
        self._syncing = False
        # Formatauswahl zurücksetzen ohne _apply_format auszulösen
        self.fmt.reset()
        self._update_preview()

    def _sync_values(self, val):
        if self._syncing or not self.sync_cb.isChecked(): return
        self._syncing = True
        for w in [self.ct, self.cb2, self.cl2, self.cr]: w.setValue(val)
        self._syncing = False

    def _marks_only(self):
        """True when the Format should only add cut marks, not resize the page."""
        return not self.press_mode.isChecked() and self.fmt_action.currentIndex() == 1

    def _target_size_pt(self):
        """Chosen target size (w_pt, h_pt), or None for '— Kein —'."""
        return self.fmt.target_size_pt()

    def _zero_margins(self):
        self._syncing = True
        for w in [self.ct, self.cb2, self.cl2, self.cr]:
            w.blockSignals(True); w.setValue(0.0); w.blockSignals(False)
        self._syncing = False

    def _apply_format(self):
        """React to Format / custom-size / action changes."""
        # Nothing to scale when the run is only stamping cut marks, so the
        # control says so rather than being quietly ignored.
        self.scale_pct.setEnabled(not self._marks_only())
        self._pct_hint.setEnabled(not self._marks_only())
        size = self._target_size_pt()
        if size is None or self._marks_only():
            self._pending_target = None
            self._cancel_geometry_read()
            # 'Kein', or marks-only: leave the page uncropped. In marks-only mode
            # the chosen size is used purely to draw cut marks (see preview/output).
            self._zero_margins()
            self._update_preview()
        else:
            self._set_margins_for_size(*size)

    def _set_margins_for_size(self, tw, th):
        """Set the four crop margins so the page is cropped/extended to (tw, th)."""
        # Run and preview must already see the chosen output size if the
        # operator presses Ausführen before the background geometry read lands.
        self._pending_target = ('size', (tw, th))
        # Preview geometry comes from the model's source mapping, including
        # rotation and foreign pages. Building a flattened PDF for two numbers
        # would parse a complex document on the GUI thread at every edit.
        pdf_path = AppState.get().current_pdf
        if not pdf_path or not os.path.isfile(pdf_path):
            return
        pages = self._get_target_pages()
        page_idx = pages[0][0] if pages else 0
        source = self._preview_source(pdf_path, page_idx)

        def apply(pw, ph):
            # Exakte Differenz — kein Runden damit Zielformat stimmt
            diff_w_mm = (pw - tw) / MM_TO_PT / 2
            diff_h_mm = (ph - th) / MM_TO_PT / 2
            # Unblocked in a finally: anything raising between the two loops
            # used to leave the four boxes muted for the life of the panel, and
            # a muted box is one whose edits never reach _update_preview — the
            # preview then sits on whatever it last drew, or on nothing.
            for w in [self.ct, self.cb2, self.cl2, self.cr]:
                w.blockSignals(True)
            try:
                self.cl2.setValue(diff_w_mm); self.cr.setValue(diff_w_mm)
                self.ct.setValue(diff_h_mm);  self.cb2.setValue(diff_h_mm)
            finally:
                for w in [self.ct, self.cb2, self.cl2, self.cr]:
                    w.blockSignals(False)
            # Remember that these margins came from the format, so the run can
            # re-derive them for every page instead of applying this one page's
            # millimetres to pages of a different size (see _format_margins).
            self._fmt_margins = self._margins_mm()
            self._pending_target = None
            self._update_preview()

        self._with_page_dimensions(source, apply)

    def _with_page_dimensions(self, source, callback):
        """Read a cold page's geometry off the GUI thread before changing fields.

        A format or percentage edit once opened and loaded the page synchronously.
        On a complex page that can hold the entire tool UI for seconds, even
        though the required answer is only two numbers in the page tree.
        """
        self._cancel_geometry_read()
        generation = self._geometry_generation
        src_path, orig, rot = source
        size = self._known_preview_size(source)
        if size[0] > 0 and size[1] > 0:
            callback(*size)
            return
        def ready(size):
            if sip.isdeleted(self):
                return
            state = AppState.get()
            if (self._geometry_generation != generation
                    or state.current_pdf != self._geometry_document):
                return
            pages = self._get_target_pages()
            current = pages[0][0] if pages else 0
            current_source = self._preview_source(state.current_pdf, current)
            if current_source != source:
                # The selected page moved while the metadata read was in
                # flight. Keep the chosen output size, but compute the spin
                # boxes against the page the tool now acts on.
                self._with_page_dimensions(current_source, callback)
                return
            self._geometry_job = None
            w, h = size
            callback(*(h, w) if rot % 180 == 90 else (w, h))

        def failed(error):
            if sip.isdeleted(self):
                return
            if self._geometry_generation == generation:
                self._geometry_job = None
                self.log.log(str(error), error=True)

        self._geometry_document = AppState.get().current_pdf
        self._geometry_job = submit(
            lambda _job: page_size_pt(src_path, orig),
            owner=self, name='crop-preview-dimensions',
            on_done=ready, on_error=failed)

    def _on_pct_edited(self, val):
        """The user typed or spun a new Skalierung value: resize the previewed
        page, centred, to `val`% of its own original size — the same way
        picking a Format overwrites hand-typed margins. Programmatic updates
        that only refresh the *display* (see _sync_pct_display) come with
        signals blocked, so they never reach this handler; only a genuine
        user edit does.
        """
        if self._marks_only():
            return
        pdf_path = AppState.get().current_pdf
        if not pdf_path or not os.path.isfile(pdf_path):
            return
        pages    = self._get_target_pages()
        page_idx = pages[0][0] if pages else 0
        source = self._preview_source(pdf_path, page_idx)
        self._pending_target = ('percent', val / 100.0)
        blocked = self.scale_check.blockSignals(True)
        self.scale_check.setChecked(True)
        self.scale_check.blockSignals(blocked)
        self._update_preview()
        def apply(pw, ph):
            self.fmt.reset()   # a typed percentage is not "the chosen Format" any more
            # A percentage names a scale, not a crop: a page at 80% whose content
            # stayed its old size is not what "Skalierung" means, so a typed value
            # turns content-fit on rather than leaving a plain centred crop behind.
            factor = val / 100.0
            self._set_margins_for_size(pw * factor, ph * factor)

        self._with_page_dimensions(source, apply)

    def _sync_pct_display(self, new_w, new_h, pw, ph):
        """Keep the Skalierung box showing the truth: how big the page (Format
        and/or margins) currently comes out, as a single percentage — the
        geometric mean of the width and height ratios, since an asymmetric
        crop has no single exact percentage. Runs after every preview render,
        signals blocked so it never re-triggers _on_pct_edited.
        """
        if self._marks_only() or pw <= 0 or ph <= 0:
            return
        pct = 100.0 * ((new_w * new_h) / (pw * ph)) ** 0.5
        blocked = self.scale_pct.blockSignals(True)
        self.scale_pct.setValue(pct)
        self.scale_pct.blockSignals(blocked)

    def _scales_content(self):
        """Will the content be scaled into the new page size?

        Purely the checkbox now: Skalierung no longer carries its own,
        independent shrink — it is a readout of, and shortcut editor for,
        the page size that Format/margins already produce (see
        _sync_pct_display / _on_pct_edited).
        """
        return self.scale_check.isChecked()

    def _margins_mm(self):
        return (self.ct.value(), self.cb2.value(), self.cl2.value(), self.cr.value())

    def _manual_margin_edited(self, *_):
        # An explicit margin edit supersedes an in-flight format/percentage
        # read. Its callback must not overwrite what the operator just typed.
        self._pending_target = None
        self._cancel_geometry_read()

    def _cancel_geometry_read(self):
        self._geometry_generation = getattr(self, '_geometry_generation', 0) + 1
        job = getattr(self, '_geometry_job', None)
        if job is not None:
            job.cancel()
        self._geometry_job = None

    def _format_margins(self):
        """(tw, th) when the four margin boxes still hold exactly what the Format
        dropdown put there — meaning "make every page this size", not "take these
        millimetres off every page". The run then re-derives the margins per page,
        so pages that differ from the previewed one still come out at the target
        size and centred instead of inheriting the first page's millimetres."""
        if self._marks_only(): return None
        size = self._target_size_pt()
        if size is None: return None
        if getattr(self, "_fmt_margins", None) != self._margins_mm(): return None
        return size

    def _effective_margins_pt(self, pw, ph):
        """(top, bottom, left, right) in points for a page of size (pw, ph) —
        derived from the chosen Format when one is active, else the four spin
        boxes. Shared by the preview and the run so they can never disagree.
        The Skalierung percentage no longer feeds in here: it is a readout of
        this result (see _sync_pct_display), and editing it writes new margins
        through _on_pct_edited/_set_margins_for_size instead of a separate
        multiplier — so there is exactly one source of truth for page size."""
        pending = getattr(self, '_pending_target', None)
        if pending is not None:
            kind, value = pending
            tw, th = ((pw * value, ph * value) if kind == 'percent'
                      else value)
            dw = (pw - tw) / 2; dh = (ph - th) / 2
            return dh, dh, dw, dw
        size = self._format_margins()
        if size is not None:
            dw = (pw - size[0]) / 2; dh = (ph - size[1]) / 2
            t = b = dh; l = r = dw
        else:
            t, b = self.ct.value()  * MM_TO_PT, self.cb2.value() * MM_TO_PT
            l, r = self.cl2.value() * MM_TO_PT, self.cr.value()  * MM_TO_PT
        return t, b, l, r

    def _get_target_pages(self):
        """(page index, uid) for the pages this run should act on.

        The index is a position in the document as displayed — the same thing
        enumerate() yields over current_pdf()'s pages — and not the page's
        original number in the file on disk.

        It used to be the original number, from model.orig(). The two agree
        only while the page manager is showing the file unchanged, which is
        why this looked fine most of the time: reorder, delete or insert
        anything and they part company, and every user of this measures
        against the flattened snapshot, where display order is the only order
        there is. Deleting the first five pages of an eight-page document left
        the run hunting for pages 5, 6 and 7 of a file that now had three, so
        it matched nothing, changed nothing, and saved a copy of the input.
        """
        state = AppState.get(); model = state.page_model
        if model and model.selected:
            return [(pos, uid) for pos, uid in enumerate(model.order)
                    if uid in model.selected]
        if model and model.order:
            cur = max(0, min(state.current_page, len(model.order)-1))
            return [(cur, model.order[cur])]
        return []

    def _preview_source(self, pdf_path, page_idx):
        """Source page and page-manager turn for one displayed position.

        A flattened page-manager snapshot has different cache keys from the
        page the viewer already rendered. The model maps its displayed position
        back to that source, including pages pulled from other tabs.
        """
        state = AppState.get()
        model = state.page_model
        if model is not None and 0 <= page_idx < len(model.order):
            uid = model.order[page_idx]
            src_path, orig = model.page_source(uid, state.current_pdf or pdf_path)
            return src_path, orig, model.get_rotation(uid)
        return pdf_path, page_idx, 0

    def _known_preview_size(self, source):
        src_path, orig, rot = source
        size = cached_page_size_pt(src_path, orig)
        if size is not None:
            w, h = size
            return (h, w) if rot % 180 == 90 else (w, h)
        return _FullPageCache.get_dims(src_path, orig, rot)

    def _request_preview_size(self, source):
        key = source[:2]
        if self._preview_meta_key == key:
            return
        if self._preview_meta_job is not None:
            self._preview_meta_job.cancel()
        self._preview_meta_key = key
        self._preview_meta_error = None

        def ready(_size):
            if sip.isdeleted(self) or self._preview_meta_key != key:
                return
            self._preview_meta_key = None
            self._pane.refresh()

        def failed(error):
            if sip.isdeleted(self) or self._preview_meta_key != key:
                return
            self._preview_meta_key = None
            self._preview_meta_error = (key, str(error))
            self._pane.refresh()

        # Metadata first: a complex content stream must not keep the numbered
        # sheet at a guessed aspect ratio while the shared render queue draws.
        self._preview_meta_job = submit(
            lambda _job: page_size_pt(*key), owner=self,
            name='crop-preview-dimensions', on_done=ready, on_error=failed)

    def _request_preview_image(self, source, render_width):
        key = (*source, render_width)
        if (self._preview_task_key == key and self._preview_task is not None
                and self._preview_task._active):
            return
        if self._preview_task is not None:
            self._preview_task.cancel()
        self._preview_gen += 1
        self._preview_task_key = key
        task = _ThumbTask(self._preview_gen, 0, source[0], source[1],
                          source[2], render_width, self._preview_signals)
        self._preview_task = task
        # The tool is showing this one sheet now. Priority 0 preempts the old
        # view's thumbnail work and survives its cancel_queued(1) calls.
        _render_queue.submit(task, 0)

    def _on_preview_image_ready(self, gen, _card, _image):
        if gen != self._preview_gen or sip.isdeleted(self):
            return
        self._preview_task = None
        self._preview_task_key = None
        self._pane.refresh()

    def _pending_preview(self, avail_w, avail_h, zoom, source_index, size=None,
                         source=None, page_idx=None, press=None):
        if size is not None and size[0] > 0 and size[1] > 0:
            pw, ph = size
            t, b, l, r = ((0, 0, 0, 0) if self.draw_crop.isChecked()
                          else self._effective_margins_pt(pw, ph))
            pw, ph = max(1.0, pw - l - r), max(1.0, ph - t - b)
            fit = self._pane.page_scale(min(avail_w / pw, avail_h / ph), zoom)
            width, height = max(1, int(pw * fit)), max(1, int(ph * fit))
        else:
            width, height = max(1, avail_w), max(1, avail_h)
        pm = QPixmap(width, height)
        pm.fill(QColor(PAPER))
        painter = QPainter(pm)
        paint_page_number(painter, pm.rect(), source_index)
        if press is not None:
            bleed, trim, _, _ = press
            paint_boxes(painter, QRectF(pm.rect()), pw, ph, {
                "CropBox": (0, 0, pw, ph), "BleedBox": bleed, "TrimBox": trim}, labels=True)
        painter.end()
        if self.draw_crop.isChecked() and source is not None and size is not None:
            # Cropping needs page-tree geometry, not decoded page content.
            self._set_crop_geometry(pm, *size, source, page_idx)
        return pm, self._crop_preview_info(tr('rendert …'))

    def _render_preview(self, avail_w, avail_h, zoom, async_load=False):
        self._crop_geometry = None
        drawing = self.draw_crop.isChecked()
        # The model resolves each displayed page to its source and rotation.
        # A preview needs no flattened PDF; require_pdf() still makes one for
        # the actual operation, where display order has to be written to disk.
        pdf_path = AppState.get().current_pdf
        if not pdf_path:
            self._sel_info.setText("")
            self._set_page_range([], 0)
            return None, tr("Keine PDF geoeffnet")
        if not os.path.isfile(pdf_path):
            # Same distinction the run makes: a document is open, its file is
            # not there any more. "No PDF open" describes a different problem
            # and sends the operator to fix the wrong one.
            self._sel_info.setText("")
            self._set_page_range([], 0)
            return None, tr("Datei nicht mehr auffindbar")
        pages    = self._get_target_pages()
        positions = self._preview_positions()
        model = AppState.get().page_model
        if model is not None and not model.selected and not self.apply_all.isChecked():
            self._preview_index = max(0, min(AppState.get().current_page,
                                             len(positions) - 1))
        self._set_page_range(positions, len(model.order) if model else 0)
        page_idx = positions[self._preview_index] if positions else (pages[0][0] if pages else 0)
        n_pages  = len(pages)
        if self.apply_all.isChecked(): self._sel_info.setText(tr("Alle Seiten"))
        elif n_pages > 1:             self._sel_info.setText(f"{n_pages} {tr('Seiten')}")
        else:                         self._sel_info.setText(f"{tr('Seite')} {page_idx+1}")

        if not drawing and self._marks_only() and self._target_size_pt() is None:
            # "Nur Schnittmarken setzen" needs a size to centre the marks on —
            # picking the mode is not enough on its own. Silently falling
            # through to "— Kein —" (no format, zero margins) used to run the
            # ordinary crop branch instead, at zero margins, and report
            # success on a file that was really just copied unchanged: no
            # marks, no error, nothing to say something was still needed.
            return None, tr("Bitte zuerst ein Format waehlen.")

        source = self._preview_source(pdf_path, page_idx)
        size = self._known_preview_size(source)
        if size[0] <= 0 or size[1] <= 0:
            if async_load:
                error = self._preview_meta_error
                if error is not None and error[0] == source[:2]:
                    return None, tr('Vorschau: {p0}').format(p0=error[1])
                self._request_preview_size(source)
                return self._pending_preview(avail_w, avail_h, zoom,
                                             source[1])
            raw_w, raw_h = page_size_pt(source[0], source[1])
            size = ((raw_h, raw_w) if source[2] % 180 == 90
                    else (raw_w, raw_h))
        pw, ph = size

        t_pt, b_pt, l_pt, r_pt = ((0.0, 0.0, 0.0, 0.0) if drawing
                                    else self._effective_margins_pt(pw, ph))

        new_w = pw - l_pt - r_pt
        new_h = ph - t_pt - b_pt
        if new_w < 1. or new_h < 1.:
            # Same refusal the run makes — better than drawing a 1pt sliver.
            return None, tr("Ränder zu groß — von der Seite bleibt nichts übrig.")
        if not drawing:
            self._sync_pct_display(new_w, new_h, pw, ph)
        do_scale = not drawing and self._scales_content()
        settings = self._press_settings()
        press = None
        if settings is not None:
            try:
                press = settings.layout(new_w, new_h, pw, ph, (t_pt, b_pt, l_pt, r_pt))
            except ValueError as exc:
                return None, str(exc)

        # Fit everything that gets drawn, not only the page that comes out.
        # Alongside the new page this draws a ghost of the one it came from,
        # and that ghost is larger than the result whenever anything is being
        # cropped away — so scaling to the result alone produced a pixmap
        # bigger than the pane, of which the user saw the middle. (It was worse
        # than that: an oversized pixmap used to drag the label, and therefore
        # the pane, out with it, and the resize brought the render straight
        # back round with more room to overflow. See PreviewPane.)
        ext_w = max(1.0, max(new_w, pw - l_pt) - min(0.0, -l_pt))
        ext_h = max(1.0, max(new_h, ph - t_pt) - min(0.0, -t_pt))
        fit = (min(avail_w / new_w, avail_h / new_h) if press is not None
               else min(avail_w / ext_w, avail_h / ext_h))
        cs = self._pane.page_scale(fit, zoom)
        cw_px = max(1, int(new_w * cs))
        ch_px = max(1, int(new_h * cs))

        target_w = max(1, int(pw * cs)); target_h = max(1, int(ph * cs))
        # A full viewer render or a page-manager thumbnail is already the same
        # source image this tool needs. Use either immediately. Only a display
        # size wider than every cached image calls for a new shared thumbnail.
        source_w = ph if source[2] % 180 == 90 else pw
        artwork_scale = max(press[2][0], press[2][3]) if press is not None else 1.0
        render_scale = min(cs * artwork_scale, 1400.0 / max(pw, ph))
        wanted_w = max(1, int(pw * render_scale))
        render_w = _thumb_render_width(max(1, int(source_w * render_scale)),
                                       cap=1536)
        image, sharp = cached_screen_page(source[0], source[1], source[2],
                                          wanted_w)
        if not sharp:
            if async_load:
                self._request_preview_image(source, render_w)
            else:
                _ThumbTask(0, 0, source[0], source[1], source[2],
                           render_w, None).run()
                image, sharp = cached_screen_page(source[0], source[1],
                                                  source[2], wanted_w)
        elif self._preview_task is not None:
            self._preview_task.cancel()
            self._preview_task = None
            self._preview_task_key = None
        if image is None:
            return self._pending_preview(avail_w, avail_h, zoom, source[1], size,
                                         source, page_idx, press)
        if press is not None:
            return self._render_press_sheet(image, pw, ph, new_w, new_h, cw_px, ch_px,
                                            press, sharp)
        pm = QPixmap.fromImage(image)
        if pm.width() != target_w or pm.height() != target_h:
            pm = pm.scaled(target_w, target_h,
                           Qt.AspectRatioMode.IgnoreAspectRatio,
                           Qt.TransformationMode.SmoothTransformation)

        gw = max(1, int(pw * cs));  gh = max(1, int(ph * cs))
        g_page_x = int(-l_pt * cs); g_page_y = int(-t_pt * cs)

        min_x = min(0, g_page_x); min_y = min(0, g_page_y)
        max_x = max(cw_px, g_page_x + gw); max_y = max(ch_px, g_page_y + gh)
        shift_x = -min_x; shift_y = -min_y
        canvas_w = max(1, max_x - min_x); canvas_h = max(1, max_y - min_y)

        rx = shift_x;          ry = shift_y
        gx = g_page_x + shift_x; gy = g_page_y + shift_y

        result = QPixmap(canvas_w, canvas_h)
        result.fill(QColor(_TV['card_bg']))
        painter = QPainter(result)

        def ghost_fill():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(100, 140, 220, 45)))
            painter.drawRect(gx, gy, gw - 1, gh - 1)

        def ghost_outline():
            ghost_pen = QPen(QColor(120, 160, 255, 200), 1)
            ghost_pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(ghost_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(gx, gy, gw - 1, gh - 1)

        changed = any([t_pt, b_pt, l_pt, r_pt])

        # The ghost of the page this came from goes underneath, so that only the
        # part of it that is being cut away is tinted. Painted over the top — as
        # it was — it laid a blue film across the result as well, and the whole
        # point of the preview is to show what will come out.
        if changed:
            ghost_fill()

        # Then the resulting page as paper. With negative margins
        # ("- erweitern", i.e. adding white space) the added strips belong to the
        # new page but carried no content, so they stayed the dark canvas colour
        # — the white space you were adding was invisible in the preview.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(PAPER)))
        painter.drawRect(rx, ry, cw_px, ch_px)

        if do_scale:
            keep = self.keep_ratio.isChecked()
            ar  = Qt.AspectRatioMode.KeepAspectRatio if keep else Qt.AspectRatioMode.IgnoreAspectRatio
            pm_s = pm.scaled(cw_px, ch_px, ar, Qt.TransformationMode.SmoothTransformation)
            draw_x = rx + (cw_px - pm_s.width())  // 2
            draw_y = ry + (ch_px - pm_s.height()) // 2
            painter.drawPixmap(draw_x, draw_y, pm_s)
            # Outline the new PAGE, not the scaled content: with "Proportionen
            # beibehalten" the content is narrower than the page, and marking the
            # content made it look as if it filled the sheet.
            painter.setPen(QPen(QColor(_TV['acc']), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rx, ry, max(1, cw_px - 1), max(1, ch_px - 1))
            if changed: ghost_outline()
        else:
            src_x = max(0, int(l_pt * cs)); src_y = max(0, int(t_pt * cs))
            src_w = min(max(1, int(new_w * cs)), pm.width()  - src_x)
            src_h = min(max(1, int(new_h * cs)), pm.height() - src_y)
            dst_x = rx + max(0, int(-l_pt * cs))
            dst_y = ry + max(0, int(-t_pt * cs))
            painter.drawPixmap(dst_x, dst_y, src_w, src_h, pm, src_x, src_y, src_w, src_h)
            painter.setPen(QPen(QColor(_TV['acc']), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rx, ry, max(1, cw_px - 1), max(1, ch_px - 1))
            if changed: ghost_outline()

        # Cut-marks-only mode: leave the page as-is and draw crop marks at the
        # chosen size, centred on the page (same marks as the N-Up tool).
        marks_size = self._target_size_pt() if self._marks_only() and not drawing else None
        if marks_size:
            tw, th = marks_size
            mx0 = (pw - tw) / 2; my0 = (ph - th) / 2
            rect = (mx0, my0, mx0 + tw, my0 + th)
            painter.setPen(QPen(QColor(INK), 1)); painter.setBrush(Qt.BrushStyle.NoBrush)
            for a, b, c, d in _crop_mark_segments([rect]):
                painter.drawLine(int(rx + a * cs), int(ry + (ph - b) * cs),
                                 int(rx + c * cs), int(ry + (ph - d) * cs))

        painter.end()
        if drawing:
            self._set_crop_geometry(result, pw, ph, source, page_idx)

        parts = [f"{pw/MM_TO_PT:.0f}x{ph/MM_TO_PT:.0f}mm"]
        if marks_size:
            parts.append(f"✂ {marks_size[0]/MM_TO_PT:.0f}x{marks_size[1]/MM_TO_PT:.0f}mm")
        elif any([t_pt, b_pt, l_pt, r_pt]):
            parts.append(f"{new_w/MM_TO_PT:.0f}x{new_h/MM_TO_PT:.0f}mm")
        info = " -> ".join(parts)
        return result, self._crop_preview_info(
            info if sharp else f"{info}  ·  {tr('rendert …')}")

    def _render_press_sheet(self, image, pw, ph, width, height, px_w, px_h, press, sharp):
        bleed, trim, placement, marks = press
        result = QPixmap(px_w, px_h)
        result.fill(QColor(PAPER))
        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        sx, sy = px_w / width, px_h / height

        def screen(box):
            x0, y0, x1, y1 = box
            return QRectF(x0 * sx, (height - y1) * sy, (x1 - x0) * sx, (y1 - y0) * sy)

        sheet = (0, 0, width, height)
        painter.setClipRect(screen(bleed))
        painter.drawImage(screen(transform_rect((0, 0, pw, ph), placement)), image)
        painter.setClipping(False)
        painter.setPen(QPen(QColor(INK), max(1.0, 0.5 * sx)))
        for x0, y0, x1, y1 in marks:
            painter.drawLine(QPointF(x0 * sx, (height - y0) * sy),
                             QPointF(x1 * sx, (height - y1) * sy))
        paint_boxes(painter, screen(sheet), width, height,
                    {"CropBox": sheet, "BleedBox": bleed, "TrimBox": trim}, labels=True)
        painter.end()
        info = "  ·  ".join(
            f"{name} {(box[2] - box[0])/MM_TO_PT:.1f} × "
            f"{(box[3] - box[1])/MM_TO_PT:.1f} mm"
            for name, box in (("CropBox", sheet), ("BleedBox", bleed), ("TrimBox", trim)))
        return result, info if sharp else f"{info}  ·  {tr('rendert …')}"

    def _run_action(self):
        import pikepdf
        src_path = self.require_pdf()
        if self.press_mode.isChecked():
            return self._run_press_layout(src_path)
        if self._marks_only() and self._target_size_pt() is None:
            # Same guard as the preview, checked before the save dialog rather
            # than after: asking where to save an operation that is about to
            # refuse is a wasted round trip, and reporting "1 Seite(n)
            # bearbeitet." on a file that was really just copied unchanged —
            # no marks, no error — is what this looked like before the guard.
            raise ValueError(tr(
                "Bitte zuerst ein Format waehlen, um Schnittmarken zu setzen."))
        out = self.save_pdf("PDF speichern als")
        if not out: raise ValueError(tr("Kein Ausgabepfad."))

        if self.apply_all.isChecked():
            from pypdf import PdfReader
            target_origs = set(range(len(PdfReader(src_path, strict=False).pages)))
        else:
            target_pages = self._get_target_pages()
            if not target_pages: raise ValueError(tr("Keine Seiten ausgewaehlt."))
            # Positions in the displayed document, which is what src_path holds
            # — see _get_target_pages.
            target_origs = {pos for pos, _ in target_pages}

        # Cut-marks-only mode: don't resize the page — just stamp crop marks at
        # the chosen size, centred on each page (shares the N-Up marks helper).
        marks_size = self._target_size_pt() if self._marks_only() else None
        if marks_size:
            tw, th = marks_size
            pdf = pikepdf.open(src_path); n_changed = 0
            for i, page in enumerate(pdf.pages):
                if i not in target_origs: continue
                # Centre the marks on the *visible* page; on a rotated page the
                # requested size is meant as seen, so it swaps in page space.
                bx0, by0, bx1, by1 = _visible_box(page)
                mw, mh = ((th, tw) if _inherited_rotate(page) in (90, 270)
                          else (tw, th))
                x0 = bx0 + ((bx1 - bx0) - mw) / 2; y0 = by0 + ((by1 - by0) - mh) / 2
                ops = _crop_marks_content_stream([(x0, y0, x0 + mw, y0 + mh)])
                page.contents_add(pikepdf.Stream(pdf, ops))
                n_changed += 1
            pdf.save(out)
            self.open_result(out, os.path.basename(out))
            return tr('Schnittmarken auf {p0} Seite(n) gesetzt ({p1:.0f}×{p2:.0f} mm).').format(p0=n_changed, p1=tw / MM_TO_PT, p2=th / MM_TO_PT)

        do_scale = self._scales_content()
        pdf = pikepdf.open(src_path)
        n_changed = 0

        for i, page in enumerate(pdf.pages):
            if i not in target_origs: continue
            # Measure the page the way the preview draws it: the visible box
            # (CropBox clipped to MediaBox) with /Rotate applied. Reading the raw
            # MediaBox instead meant the millimetres came off the wrong edges on
            # any page with a CropBox or a /Rotate, and a MediaBox that did not
            # start at (0,0) shifted the whole content.
            box = _visible_box(page)
            rot = _inherited_rotate(page)
            R   = _display_matrix(box, rot)
            pw, ph = _visible_size(page)

            # With a Format selected this derives the margins from *this* page,
            # so a document with mixed page sizes ends up all one size and
            # centred instead of inheriting the previewed page's millimetres.
            t_pt, b_pt, l_pt, r_pt = self._effective_margins_pt(pw, ph)

            # Neue Seitengröße
            new_w = pw - l_pt - r_pt
            new_h = ph - t_pt - b_pt
            if new_w < 1.0 or new_h < 1.0:
                raise ValueError(tr("Ränder zu groß — von der Seite bleibt nichts übrig."))

            if do_scale:
                if self.keep_ratio.isChecked():
                    # Proportionen beibehalten: kleinerer Faktor, zentriert
                    s = min(new_w/pw, new_h/ph)
                    C = (s, 0.0, 0.0, s, (new_w - pw*s)/2, (new_h - ph*s)/2)
                else:
                    # Strecken: Inhalt füllt neuen Rahmen exakt
                    C = (new_w/pw, 0.0, 0.0, new_h/ph, 0.0, 0.0)
            else:
                # Nur Rahmen verschieben, Inhalt bleibt
                C = (1.0, 0.0, 0.0, 1.0, -l_pt, -b_pt)
            apply_visible_transform(page, pdf, _mat_mul(R, C), box, new_w, new_h)
            n_changed += 1

        pdf.save(out)
        self.open_result(out, os.path.basename(out))
        return tr('{p0} Seite(n) bearbeitet.').format(p0=n_changed)

    def _run_press_layout(self, src_path):
        settings = self._press_settings()
        if settings is None:
            raise ValueError(tr("Zuerst das Beschnittrechteck abschließen."))
        positions = None if self.apply_all.isChecked() else frozenset(
            pos for pos, _ in self._get_target_pages())
        if positions == frozenset():
            raise ValueError(tr("Keine Seiten ausgewaehlt."))
        margins = tuple(mm * MM_TO_PT for mm in self._margins_mm())
        pending = getattr(self, "_pending_target", None)
        target = pending or ("size", self._format_margins())
        out = self.save_pdf("PDF speichern als")
        if not out:
            raise ValueError(tr("Kein Ausgabepfad."))

        def done(count):
            self.open_result(out, os.path.basename(out))
            self.log.log(tr('{p0} Seite(n) bearbeitet.').format(p0=count))

        self.run_async(lambda report: write_press_boxes(
            src_path, out, positions, margins, target, settings, report), done)
