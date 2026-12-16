"""
Zuschneiden / Skalieren — trim or extend the page, fit it to a paper size,
and set cut marks. Shows the sheet it is about to produce.
"""
import os
import weakref
from tools.render.caches import _FullPageCache, cached_screen_page
from tools.render.queue import _ThumbSignals, _ThumbTask, _render_queue, _thumb_render_width
from tools.theme import INK, PAPER, _TV, _register_themed
from PyQt6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QHBoxLayout, QLabel,
                             QPushButton, QRubberBand, QSplitter, QVBoxLayout, QWidget)
from PyQt6.QtCore import Qt, QEvent, QRectF, QPointF, QSignalBlocker
from PyQt6.QtGui import (QColor, QKeySequence, QPainter, QPainterPath, QPen, QPixmap,
                         QUndoCommand, QUndoStack)
from PyQt6 import sip
from tools.app_state import AppState
from tools._base import BasePanel
from tools.i18n import tr
from tools.pagebox import is_quarter_turned, transform_rect
from tools.panels._shared import MM_TO_PT, PaperFormatSelector, PreviewPane, PreviewPageBar
from tools.panels._crop_controls import BoxSection, Insets, field_pair, measurement
from tools.panels._press_boxes import PressBoxes, resolve_boxes, write_press_boxes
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
        self._media_target = None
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

        splitter.addWidget(self.build_tool_sidebar(beside_viewer=True))
        self._tool_footer.layout().insertLayout(1, self._scope)
        self.log.hide()
        self.log.textChanged.connect(self._show_log)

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
        self._preview_info.setMinimumWidth(1)
        self._preview.setWordWrap(True)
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
        self._preview_index = 0
        for section in self.sections:
            section.size_label.setText("—")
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
        self.sheet = BoxSection(tr("Beschnitt"), "CropBox")
        self.media = BoxSection(tr("Papierformat"), "MediaBox")
        self.bleed = BoxSection(tr("Motiv und Anschnitt"), "BleedBox")
        self.trim = BoxSection(tr("Endformat"), "TrimBox")
        self.sections = (self.sheet, self.media, self.bleed, self.trim)
        self._section_group = QButtonGroup(self)
        for section in self.sections:
            self._section_group.addButton(section.button)
            layout.addWidget(section)
        self.sheet.button.setChecked(True)

        self._build_sheet_controls()
        self._build_media_controls()
        self._build_artwork_controls()
        self._build_trim_controls()
        for selector in (self._media_format, self._trim_format):
            selector.landscape.hide()
            # Leave room for four-digit stock sizes and the unit at 340 px.
            for field in (selector.width_mm, selector.height_mm):
                field.setFixedWidth(112)
                field.setKeyboardTracking(False)

        self._reset = QPushButton(tr("Zurücksetzen"))
        self._reset.setObjectName("secondaryBtn")
        self._reset.clicked.connect(self._reset_values)
        self.apply_all = QCheckBox(tr("Alle PDF-Seiten"))
        self._sel_info = QLabel()
        self._sel_info.setObjectName("dimLabel")
        self._scope = QHBoxLayout()
        self._scope.addWidget(self.apply_all)
        self._scope.addStretch()
        self._scope.addWidget(self._sel_info)

        self._media_format.changed.connect(self._media_changed)
        self._media_pct.valueChanged.connect(self._on_media_pct_edited)
        self._crop_edges.changed.connect(self._manual_margin_edited)
        self.draw_crop.toggled.connect(self._toggle_draw_crop)
        self.sheet.button.toggled.connect(self._sheet_toggled)
        self._placement.currentIndexChanged.connect(self._placement_changed)
        self._safe_margin.valueChanged.connect(self._update_preview)
        self._bleed_insets.changed.connect(self._update_preview)
        for field in self._offset_fields + self._trim_offsets:
            field.valueChanged.connect(self._update_preview)
        self._trim_format.changed.connect(self._trim_format_changed)
        self._grow_bleed.toggled.connect(self._trim_format_changed)
        self._trim_insets.changed.connect(self._update_preview)
        self._press_marks.toggled.connect(self._update_preview)
        self.apply_all.toggled.connect(self._update_preview)
        self._custom_scale.hide()
        self._safe_row.hide()

    def _build_sheet_controls(self):
        self._crop_edges = Insets(tr("Ränder"), signed=True)
        self.cl2, self.ct, self.cr, self.cb2 = self._crop_edges.fields
        self.sync_cb = self._crop_edges.link
        self.sheet.form.addWidget(self._crop_edges)
        self._crop_hint = QLabel(tr("+ schneidet ab, − erweitert das Papier."))
        self._crop_hint.setObjectName("dimLabel")
        self.sheet.form.addWidget(self._crop_hint)
        self.draw_crop = QPushButton(tr("Beschnittrechteck zeichnen"))
        self.draw_crop.setCheckable(True)
        self.draw_crop.setObjectName("secondaryBtn")
        self.sheet.form.addWidget(self.draw_crop)

    def _build_media_controls(self):
        self._media_format = PaperFormatSelector(before=[tr("Wie Vorlage")])
        self.media.form.addWidget(self._media_format)
        self._media_pct = measurement(tr("Skalierung"), 5, 400)
        self._media_pct.setDecimals(1)
        self._media_pct.setSuffix(" %")
        self._media_pct.setValue(100)
        self._media_pct.setSingleStep(5)
        self._media_pct.setFixedWidth(106)
        self._media_row = QWidget()
        row = QHBoxLayout(self._media_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel(tr("Skalierung")))
        row.addWidget(self._media_pct)
        self.media.form.addWidget(self._media_row)
        self._media_pct.setToolTip(tr("Skaliert die MediaBox relativ zur Ausgangsseite."))

    def _build_artwork_controls(self):
        self._placement = QComboBox()
        self._placement.setAccessibleName(tr("Motiv"))
        for label, key in (
            (tr("Originalgröße (100 %)"), "actual"),
            (tr("In die BleedBox einpassen"), "fit"),
            (tr("BleedBox füllen und zuschneiden"), "fill"),
            (tr("Auf BleedBox strecken"), "stretch"),
            (tr("Mit Sicherheitsabstand einpassen"), "safe"),
            (tr("Eigene Skalierung"), "custom"),
        ):
            self._placement.addItem(label, key)
        self.bleed.form.addWidget(self._placement)
        self._safe_margin = measurement(tr("Abstand zur Schnittkante"))
        self._safe_margin.setValue(3)
        self._safe_margin.setFixedWidth(106)
        self._safe_row = QWidget()
        safe = QHBoxLayout(self._safe_row)
        safe.setContentsMargins(0, 0, 0, 0)
        safe.addWidget(QLabel(tr("Abstand zur Schnittkante")))
        safe.addWidget(self._safe_margin)
        self.bleed.form.addWidget(self._safe_row)

        self._custom_scale = QWidget()
        custom = QVBoxLayout(self._custom_scale)
        custom.setContentsMargins(0, 0, 0, 0)
        axes = (tr("Breite"), tr("Höhe"))
        self._factors = tuple(measurement(axis, 0.1, 2000) for axis in axes)
        for field in self._factors:
            field.setValue(100)
            field.setSuffix(" %")
            field.valueChanged.connect(self._factor_edited)
        custom.addLayout(field_pair(axes, self._factors))
        self.keep_ratio = QCheckBox(tr("Proportionen beibehalten"))
        self.keep_ratio.setChecked(True)
        self.keep_ratio.toggled.connect(self._link_factors)
        custom.addWidget(self.keep_ratio)
        self.bleed.form.addWidget(self._custom_scale)
        self._bleed_insets = Insets(tr("Abstände zur CropBox"))
        self._bleed_edges = self._bleed_insets.fields
        self.bleed.form.addWidget(self._bleed_insets)
        self._derived_hint = QLabel(tr("Die BleedBox folgt dem Endformat und dem Anschnitt."))
        self._derived_hint.setWordWrap(True)
        self._derived_hint.setObjectName("dimLabel")
        self.bleed.form.addWidget(self._derived_hint)
        self._derived_hint.hide()
        offsets = (tr("Versatz rechts"), tr("Versatz unten"))
        self._offset_fields = tuple(measurement(label, -2000) for label in offsets)
        self.bleed.form.addLayout(field_pair(offsets, self._offset_fields))

    def _build_trim_controls(self):
        self._trim_format = PaperFormatSelector(before=[tr("Abstände zur BleedBox")])
        self.trim.form.addWidget(self._trim_format)
        self._grow_bleed = QCheckBox(tr("Anschnitt zum Endformat addieren"))
        self.trim.form.addWidget(self._grow_bleed)
        self._grow_bleed.hide()
        self._trim_position = QWidget()
        position = QVBoxLayout(self._trim_position)
        position.setContentsMargins(0, 0, 0, 0)
        axes = (tr("Endformat X"), tr("Endformat Y"))
        self._trim_offsets = tuple(measurement(axis, -2000) for axis in axes)
        position.addLayout(field_pair(axes, self._trim_offsets))
        self.trim.form.addWidget(self._trim_position)
        self._trim_position.hide()
        self._trim_insets = Insets(tr("Anschnitt"))
        self._trim_edges = self._trim_insets.fields
        self.trim.form.addWidget(self._trim_insets)
        self._press_marks = QCheckBox(tr("Schnittmarken hinzufügen"))
        self._press_marks.setToolTip(tr("Schnittmarken außerhalb der BleedBox"))
        self.trim.form.addWidget(self._press_marks)

    def build_action_row(self, row):
        row.addWidget(self._reset)
        super().build_action_row(row)
        # Stop takes Reset's space while running, even on narrow sidebars.
        self.stop_btn.installEventFilter(self)

    def _sheet_toggled(self, expanded):
        if not expanded:
            self.draw_crop.setChecked(False)

    def _placement_changed(self):
        mode = self._placement.currentData()
        self._custom_scale.setVisible(mode == "custom")
        self._safe_row.setVisible(mode == "safe")
        self._update_preview()

    def _factor_edited(self, value):
        if self.keep_ratio.isChecked():
            for field in self._factors:
                with QSignalBlocker(field):
                    field.setValue(value)
        self._update_preview()

    def _link_factors(self, linked):
        if linked:
            self._factor_edited(self._factors[0].value())

    def _trim_format_changed(self):
        manual = self._trim_format.target_size_pt() is None
        derived = not manual and self._grow_bleed.isChecked()
        self._grow_bleed.setVisible(not manual)
        self._trim_position.setVisible(derived)
        self._bleed_insets.setVisible(not derived)
        self._derived_hint.setVisible(derived)
        self._trim_insets.setVisible(manual or derived)
        self._trim_format.landscape.setVisible(not manual)
        self._update_preview()

    def _press_settings(self):
        trim_size = self._trim_format.target_size_pt()
        trim_offset = None
        if trim_size and self._grow_bleed.isChecked():
            trim_offset = tuple(field.value() * MM_TO_PT for field in self._trim_offsets)
        return PressBoxes(
            bleed=self._bleed_insets.points(),
            trim=self._trim_insets.points(),
            placement=self._placement.currentData(),
            offset=tuple(field.value() * MM_TO_PT for field in self._offset_fields),
            marks=self._press_marks.isChecked(),
            trim_size=trim_size,
            safety=self._safe_margin.value() * MM_TO_PT,
            factors=tuple(field.value() / 100 for field in self._factors),
            trim_offset=trim_offset)

    def _show_log(self):
        self.log.setVisible(not self.log.document().isEmpty())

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
        # Compare the existing crop against the uncropped source while
        # drawing. Keep this tint off the production sheet and out of the PDF.
        top, bottom, left, right = self._effective_margins_pt(pw, ph)
        if max(top, bottom, left, right) <= 0:
            return
        sx, sy = rect.width() / pw, rect.height() / ph
        kept = rect.adjusted(left * sx, top * sy, -right * sx, -bottom * sy)
        if kept.isEmpty():
            return
        painter = QPainter(pixmap)
        tint = QColor(_TV["acc"])
        tint.setAlpha(44)
        mask = QPainterPath()
        mask.addRect(rect)
        mask.addRect(kept)
        painter.fillPath(mask, tint)
        painter.setPen(QPen(QColor(_TV["acc"]), 1, Qt.PenStyle.DashLine))
        painter.drawRect(kept)
        painter.end()

    def _crop_point(self, position, rect):
        # A drag may begin outside the displayed page (in the preview around
        # it), but the rectangle itself is kept on the page: drawing only cuts,
        # it never grows a CropBox beyond the visible source page.
        return QPointF(max(rect.left(), min(rect.right(), position.x())),
                       max(rect.top(), min(rect.bottom(), position.y())))

    def eventFilter(self, obj, event):
        if obj is getattr(self, "stop_btn", None) and event.type() in (
                QEvent.Type.ShowToParent, QEvent.Type.HideToParent):
            self._reset.setVisible(self.stop_btn.isHidden())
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
        # The rectangle is clamped to the page, so a drawn crop only cuts.
        margins = ((chosen.top() - rect.top()) * ph / rect.height(),
                   (rect.bottom() - chosen.bottom()) * ph / rect.height(),
                   (chosen.left() - rect.left()) * pw / rect.width(),
                   (rect.right() - chosen.right()) * pw / rect.width())
        before = self._crop_settings()
        after = dict(before, margins=tuple(round(max(0.0, p / MM_TO_PT), 2)
                                           for p in margins),
                     equal=False)
        after["placement"] = self._placement.findData("actual")
        if before != after:
            self._crop_undo.push(_CropSettingsCommand(self, before, after))
        else:
            self.draw_crop.setChecked(False)

    def _crop_settings(self):
        return dict(margins=self._margins_mm(), equal=self.sync_cb.isChecked(),
                    format=self._media_format.combo.currentIndex(),
                    percent=self._media_pct.value(),
                    placement=self._placement.currentIndex(),
                    target=self._media_target)

    def _restore_crop_settings(self, state):
        # Block all related signals: undo must restore a single coherent state,
        # without equal margins or a late format read overwriting the rectangle.
        controls = [self.ct, self.cb2, self.cl2, self.cr, self.sync_cb,
                    self._media_format.combo, self._media_pct, self._placement]
        blocked = [control.blockSignals(True) for control in controls]
        try:
            for field, mm in zip(controls[:4], state['margins']):
                field.setMaximum(max(field.maximum(), mm))
                field.setValue(mm)
            self.sync_cb.setChecked(state['equal'])
            self._media_format.combo.setCurrentIndex(state['format'])
            self._media_pct.setValue(state['percent'])
            self._placement.setCurrentIndex(state['placement'])
            self._media_target = state['target']
        finally:
            for control, was_blocked in zip(controls, blocked):
                control.blockSignals(was_blocked)
        self._crop_edges.sync_fields()
        self._media_format._sync_custom_row()
        self._media_format.landscape.setVisible(
            self._media_format.target_size_pt() is not None)
        self._placement_changed()
        self._cancel_crop_drag()
        self.draw_crop.setChecked(False)
        self._pane.refresh()

    def _apply_theme(self):
        t = _TV
        self.apply_split_view_theme()
        super()._apply_theme()
        self._tool_left_w.setStyleSheet(self._tool_left_w.styleSheet() + f"""
            QWidget#boxSection {{background:{t['panel_bg']};border:1px solid {t['border']};
                                 border-radius:7px;}}
            QWidget#boxBody, QWidget#boxBody > QWidget, QPushButton#boxHeader QLabel {{
                background:transparent;
            }}
            QPushButton#boxHeader {{background:{t['btn_bg']};border:1px solid transparent;
                                    border-radius:6px;padding:0;}}
            QPushButton#boxHeader:hover {{background:{t['hover']};}}
            QPushButton#boxHeader:checked {{background:{t['sel_bg']};}}
            QPushButton#boxHeader:focus {{border:1px solid {t['acc']};}}
            QLabel#boxTitle {{font-weight:600;font-size:13px;}}
            QLabel#boxName {{font-size:11px;color:{t['dim']};}}
            QLabel#boxSize {{font-size:12px;color:{t['text']};}}
            QFrame#separator {{border:none;background:{t['border']};}}
            QWidget#boxBody QDoubleSpinBox, QWidget#boxBody QComboBox {{
                min-height:30px;background:{t['input_bg']};
            }}
            QWidget#boxBody QPushButton#secondaryBtn {{min-height:24px;padding:4px 8px;}}
            QWidget#boxBody QPushButton#secondaryBtn:checked {{
                background:{t['sel_bg']};border-color:{t['acc']};
            }}
        """)
        self._tool_footer.setStyleSheet(self._tool_footer.styleSheet() + f"""
            QFrame#separator {{border:none;background:{t['border']};}}
        """)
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
        super().closeEvent(event)

    def _reset_values(self):
        self._media_target = None
        self._crop_undo.clear()
        self.draw_crop.setChecked(False)
        for selector in (self._media_format, self._trim_format):
            with QSignalBlocker(selector):
                selector.reset()
                selector.landscape.setChecked(False)
                selector.landscape.hide()
        with QSignalBlocker(self._media_pct):
            self._media_pct.setValue(100)
        for editor in (self._crop_edges, self._bleed_insets, self._trim_insets):
            editor.link.setChecked(False)
            for field in editor.fields:
                with QSignalBlocker(field):
                    field.setValue(0)
        for field in self._offset_fields + self._trim_offsets:
            field.setValue(0)
        self._grow_bleed.setChecked(False)
        for field in self._factors:
            field.setValue(100)
        self._safe_margin.setValue(3)
        self._placement.setCurrentIndex(0)
        self.keep_ratio.setChecked(True)
        self._press_marks.setChecked(False)
        self.sheet.button.setChecked(True)
        self._trim_format_changed()
        self._update_preview()
        self.log.clear_log()

    def _media_changed(self):
        """React to MediaBox format / custom-size / orientation changes."""
        size = self._media_format.target_size_pt()
        self._media_target = ("size", size) if size is not None else None
        self._media_format.landscape.setVisible(size is not None)
        self._update_preview()

    def _on_media_pct_edited(self, val):
        """Scale the MediaBox relative to the source page by a percentage.

        The width/height fields and standard-format choice are the same
        instruction in other units; the percentage readout tracks any of them.
        """
        self._media_target = ("percent", val / 100.0)
        self._media_format.landscape.setVisible(True)
        size = self._current_preview_size()
        if size is not None:
            pw, ph = size
            self._show_media_mm(pw * val / 100.0, ph * val / 100.0)
        # The old percentage control resized the page around the artwork too;
        # fitting the artwork keeps a percentage change a scale, not a crop.
        self._placement.setCurrentIndex(self._placement.findData("fit"))
        self._update_preview()

    def _current_preview_size(self):
        pdf_path = AppState.get().current_pdf
        if not pdf_path or not os.path.isfile(pdf_path):
            return None
        pages = self._get_target_pages()
        page_idx = pages[0][0] if pages else 0
        source = self._preview_source(pdf_path, page_idx)
        size = self._known_preview_size(source)
        return size if size[0] > 0 and size[1] > 0 else None

    def _show_media_mm(self, width_pt, height_pt):
        """Reflect a percentage-driven MediaBox in the selector's mm fields."""
        fmt = self._media_format
        controls = [fmt.combo, fmt.width_mm, fmt.height_mm]
        blocked = [control.blockSignals(True) for control in controls]
        try:
            custom = fmt.combo.findText(tr("Benutzerdefiniert (mm)"))
            if custom >= 0:
                fmt.combo.setCurrentIndex(custom)
            fmt.width_mm.setValue(width_pt / MM_TO_PT)
            fmt.height_mm.setValue(height_pt / MM_TO_PT)
            fmt._sync_custom_row()
        finally:
            for control, was_blocked in zip(controls, blocked):
                control.blockSignals(was_blocked)

    def _sync_media_pct(self, media_w, media_h, pw, ph):
        """Keep the scale readout true for mm/standard-size MediaBox changes."""
        if pw <= 0 or ph <= 0:
            return
        pct = 100.0 * ((media_w * media_h) / (pw * ph)) ** 0.5
        blocked = self._media_pct.blockSignals(True)
        self._media_pct.setValue(pct)
        self._media_pct.blockSignals(blocked)
        if self._media_target is not None and self._media_target[0] == "percent":
            self._show_media_mm(media_w, media_h)

    def _margins_mm(self):
        return (self.ct.value(), self.cb2.value(), self.cl2.value(), self.cr.value())

    def _manual_margin_edited(self, *_):
        self._update_preview()

    def _effective_margins_pt(self, pw, ph):
        return tuple(mm * MM_TO_PT for mm in self._margins_mm())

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
            return (h, w) if is_quarter_turned(rot) else (w, h)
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
                         source=None, page_idx=None, press=None,
                         media_box=None, crop_box=None):
        drawing = self.draw_crop.isChecked()
        if size is not None and size[0] > 0 and size[1] > 0:
            pw, ph = size
            if media_box is None or crop_box is None:
                margins = ((0.0, 0.0, 0.0, 0.0) if drawing
                           else tuple(mm * MM_TO_PT for mm in self._margins_mm()))
                try:
                    media_box, crop_box, _origin, _edges = resolve_boxes(
                        pw, ph, margins, None if drawing else self._media_target)
                except ValueError:
                    media_box = crop_box = (0.0, 0.0, pw, ph)
            media_w = media_box[2] - media_box[0]
            media_h = media_box[3] - media_box[1]
            fit = self._pane.page_scale(
                min(avail_w / media_w, avail_h / media_h), zoom)
            width, height = max(1, int(media_w * fit)), max(1, int(media_h * fit))
        else:
            width, height = max(1, avail_w), max(1, avail_h)
            media_box = crop_box = None
        pm = QPixmap(width, height)
        pm.fill(QColor(PAPER))
        painter = QPainter(pm)
        paint_page_number(painter, pm.rect(), source_index)
        if media_box is not None and press is not None:
            bleed, trim, _, _ = press
            media_w = media_box[2] - media_box[0]
            media_h = media_box[3] - media_box[1]
            paint_boxes(painter, QRectF(pm.rect()), media_w, media_h, {
                "MediaBox": media_box, "CropBox": crop_box,
                "BleedBox": bleed, "TrimBox": trim})
        painter.end()
        if drawing and source is not None and size is not None:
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
        if self.apply_all.isChecked():
            n_pages = len(positions)
        if n_pages > 1:
            self._sel_info.setText(f"{n_pages} {tr('Seiten')}")
        else:
            self._sel_info.setText(f"{tr('Seite')} {page_idx + 1}")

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
            size = ((raw_h, raw_w) if is_quarter_turned(source[2])
                    else (raw_w, raw_h))
        pw, ph = size
        if drawing:
            margins_pt = (0.0, 0.0, 0.0, 0.0)
            media_target = None
        else:
            margins_pt = tuple(mm * MM_TO_PT for mm in self._margins_mm())
            media_target = self._media_target
        try:
            media_box, crop_box, origin, edges = resolve_boxes(
                pw, ph, margins_pt, media_target)
        except ValueError as exc:
            if not drawing:
                for section in self.sections:
                    section.size_label.setText("—")
            return None, str(exc)
        media_w = media_box[2] - media_box[0]
        media_h = media_box[3] - media_box[1]
        crop_w = crop_box[2] - crop_box[0]
        crop_h = crop_box[3] - crop_box[1]
        press = None
        if not drawing:
            self._sync_media_pct(media_w, media_h, pw, ph)
            self.media.set_size(media_w, media_h)
            self.sheet.set_size(crop_w, crop_h)
            try:
                press = self._press_settings().layout(
                    crop_w, crop_h, pw, ph, edges, origin=origin)
            except ValueError as exc:
                self.bleed.size_label.setText("—")
                self.trim.size_label.setText("—")
                return None, str(exc)
            for section, box in zip((self.bleed, self.trim), press[:2]):
                section.set_size(box[2] - box[0], box[3] - box[1])
        else:
            self.media.set_size(media_w, media_h)
            self.sheet.set_size(crop_w, crop_h)
        fit = min(avail_w / media_w, avail_h / media_h)
        cs = self._pane.page_scale(fit, zoom)
        cw_px = max(1, int(media_w * cs))
        ch_px = max(1, int(media_h * cs))

        # A full viewer render or a page-manager thumbnail is already the same
        # source image this tool needs. Use either immediately. Only a display
        # size wider than every cached image calls for a new shared thumbnail.
        source_w = ph if is_quarter_turned(source[2]) else pw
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
                                         source, page_idx, press,
                                         media_box, crop_box)
        if drawing:
            pm = QPixmap.fromImage(image).scaled(
                cw_px, ch_px, Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation)
            self._set_crop_geometry(pm, pw, ph, source, page_idx)
            return pm, self._crop_preview_info(tr("Rechteck ziehen · Esc zum Abbrechen"))
        return self._render_sheet(image, pw, ph, media_w, media_h, cw_px, ch_px,
                                  press, crop_box, sharp)

    def _render_sheet(self, image, pw, ph, width, height, px_w, px_h, press,
                      crop_box, sharp):
        media = (0.0, 0.0, width, height)
        bleed, trim, placement, marks = press
        result = QPixmap(px_w, px_h)
        result.fill(QColor(PAPER))
        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        sx, sy = px_w / width, px_h / height

        def screen(box):
            x0, y0, x1, y1 = box
            return QRectF(x0 * sx, (height - y1) * sy, (x1 - x0) * sx, (y1 - y0) * sy)

        painter.setClipRect(screen(bleed))
        painter.drawImage(screen(transform_rect((0, 0, pw, ph), placement)), image)
        painter.setClipping(False)
        painter.setPen(QPen(QColor(INK), max(1.0, 0.5 * sx)))
        for x0, y0, x1, y1 in marks:
            painter.drawLine(QPointF(x0 * sx, (height - y0) * sy),
                             QPointF(x1 * sx, (height - y1) * sy))
        boxes = {"MediaBox": media, "CropBox": crop_box,
                 "BleedBox": bleed, "TrimBox": trim}
        if media == crop_box == bleed == trim:
            painter.setPen(QPen(QColor(_TV['acc']), 2))
            painter.drawRect(screen(media).adjusted(1, 1, -1, -1))
            info = f"{width / MM_TO_PT:.1f} × {height / MM_TO_PT:.1f} mm"
            if abs(width - pw) > .01 or abs(height - ph) > .01:
                info = f"{pw / MM_TO_PT:.1f} × {ph / MM_TO_PT:.1f} mm  →  {info}"
        else:
            paint_boxes(painter, screen(media), width, height, boxes)
            info = "  ·  ".join(
                f"{name} {(box[2] - box[0])/MM_TO_PT:.1f} × "
                f"{(box[3] - box[1])/MM_TO_PT:.1f} mm"
                for name, box in boxes.items())
        painter.end()
        return result, info if sharp else f"{info}  ·  {tr('rendert …')}"

    def _run_action(self):
        src_path = self.require_pdf()
        if self.draw_crop.isChecked():
            raise ValueError(tr("Zuerst das Beschnittrechteck abschließen."))
        positions = None if self.apply_all.isChecked() else frozenset(
            pos for pos, _ in self._get_target_pages())
        if positions is not None and not positions:
            raise ValueError(tr("Keine Seiten ausgewaehlt."))
        margins = tuple(mm * MM_TO_PT for mm in self._margins_mm())
        settings = self._press_settings()
        target = self._media_target
        out = self.save_pdf("PDF speichern als")
        if not out:
            raise ValueError(tr("Kein Ausgabepfad."))

        def done(count):
            self.open_result(out, os.path.basename(out))
            self.log.log(tr('{p0} Seite(n) bearbeitet.').format(p0=count))

        self.run_async(lambda report: write_press_boxes(
            src_path, out, positions, margins, target, settings, report), done)
