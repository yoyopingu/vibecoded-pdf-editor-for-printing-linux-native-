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
from tools.panels._cropmarks import _crop_mark_segments
from tools.panels._press_boxes import PressBoxes, sheet_margins, write_press_boxes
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
        self._sheet_target = ("size", None)
        self._pending_target = None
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
        self._cancel_geometry_read()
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
        self.fmt_action = QComboBox()
        self.fmt_action.addItems([tr("Seitenlayout"), tr("Nur Schnittmarken setzen")])
        self.fmt_action.setAccessibleName(tr("Vorgang"))
        layout.addWidget(self.fmt_action)

        self.sheet = BoxSection(tr("Papierformat"), "CropBox")
        self.bleed = BoxSection(tr("Motiv und Anschnitt"), "BleedBox")
        self.trim = BoxSection(tr("Endformat"), "TrimBox")
        self.sections = (self.sheet, self.bleed, self.trim)
        self._section_group = QButtonGroup(self)
        for section in self.sections:
            self._section_group.addButton(section.button)
            layout.addWidget(section)
        self.sheet.button.setChecked(True)

        self._build_sheet_controls()
        self._build_artwork_controls()
        self._build_trim_controls()
        for selector in (self._sheet_format, self._marks_format, self._trim_format):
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

        self.fmt_action.currentIndexChanged.connect(self._action_changed)
        self._sheet_format.changed.connect(self._apply_format)
        self._marks_format.changed.connect(self._apply_format)
        self.scale_pct.valueChanged.connect(self._on_pct_edited)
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
        self._sheet_format = PaperFormatSelector(before=[tr("Wie Vorlage")])
        self._marks_format = PaperFormatSelector(before=[tr("Format wählen …")])
        self.sheet.form.addWidget(self._sheet_format)
        self.sheet.form.addWidget(self._marks_format)
        self._marks_format.hide()
        self.scale_pct = measurement(tr("Seitengröße"), 5, 400)
        self.scale_pct.setDecimals(1)
        self.scale_pct.setSuffix(" %")
        self.scale_pct.setValue(100)
        self.scale_pct.setSingleStep(5)
        self.scale_pct.setFixedWidth(106)
        self._scale_row = QWidget()
        scale = QHBoxLayout(self._scale_row)
        scale.setContentsMargins(0, 0, 0, 0)
        scale.addWidget(QLabel(tr("Seitengröße")))
        scale.addWidget(self.scale_pct)
        self.sheet.form.addWidget(self._scale_row)
        self.scale_pct.setToolTip(tr("Eingabe skaliert jede Seite relativ zu ihrer Ausgangsgröße."))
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

    def _action_changed(self):
        marks_only = self._marks_only()
        title = tr("Endformat") if marks_only else tr("Papierformat")
        self.sheet.caption.setText(title)
        self.sheet.tag.setText(tr("Schnittmarken") if marks_only else "CropBox")
        self.sheet.button.setAccessibleName(f"{title} · {self.sheet.tag.text()}")
        self.sheet.button.setChecked(True)
        self._marks_format.setVisible(marks_only)
        for widget in (self._sheet_format, self.bleed, self.trim, self._scale_row,
                       self._crop_edges, self._crop_hint, self.draw_crop):
            widget.setVisible(not marks_only)
        self.draw_crop.setChecked(False)
        if marks_only:
            self._cancel_geometry_read()
            # Preserve the shortcut of choosing a format first, then switching
            # to marks only. Keep subsequent changes local to each operation.
            source = self._sheet_format
            if (self._marks_format.target_size_pt() is None
                    and source.target_size_pt() is not None):
                with QSignalBlocker(self._marks_format):
                    self._marks_format.set_custom_size(
                        source.width_mm.value(), source.height_mm.value())
                    self._marks_format.landscape.setChecked(source.landscape.isChecked())
                    self._marks_format.combo.setCurrentIndex(source.combo.currentIndex())
                self._marks_format.landscape.show()
        self._update_preview()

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
                     equal=False, format=0, action=0,
                     target=("size", None))
        after["placement"] = self._placement.findData("actual")
        if before != after:
            self._crop_undo.push(_CropSettingsCommand(self, before, after))
        else:
            self.draw_crop.setChecked(False)

    def _crop_settings(self):
        return dict(margins=self._margins_mm(), equal=self.sync_cb.isChecked(),
                    format=self.fmt.combo.currentIndex(),
                    action=self.fmt_action.currentIndex(), percent=self.scale_pct.value(),
                    placement=self._placement.currentIndex(),
                    target=self._sheet_target)

    def _restore_crop_settings(self, state):
        # Block all related signals: undo must restore a single coherent state,
        # without equal margins or a late format read overwriting the rectangle.
        self._cancel_geometry_read()
        self.fmt_action.setCurrentIndex(state['action'])
        controls = [self.ct, self.cb2, self.cl2, self.cr, self.sync_cb,
                    self.fmt.combo, self.scale_pct,
                    self._placement]
        blocked = [control.blockSignals(True) for control in controls]
        try:
            for field, mm in zip(controls[:4], state['margins']):
                field.setMaximum(max(field.maximum(), mm))
                field.setValue(mm)
            self.sync_cb.setChecked(state['equal'])
            self.fmt.combo.setCurrentIndex(state['format'])
            self.scale_pct.setValue(state['percent'])
            self._placement.setCurrentIndex(state['placement'])
            self._sheet_target = state['target']
        finally:
            for control, was_blocked in zip(controls, blocked):
                control.blockSignals(was_blocked)
        self._crop_edges.sync_fields()
        self.fmt._sync_custom_row()
        self.fmt.landscape.setVisible(self._target_size_pt() is not None)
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
        self._cancel_geometry_read()
        super().closeEvent(event)

    def _reset_values(self):
        self._cancel_geometry_read()
        self._sheet_target = ("size", None)
        self._crop_undo.clear()
        self.draw_crop.setChecked(False)
        self.fmt_action.setCurrentIndex(0)
        for selector in (self._sheet_format, self._marks_format, self._trim_format):
            with QSignalBlocker(selector):
                selector.reset()
                selector.landscape.setChecked(False)
                selector.landscape.hide()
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
        self._apply_format()
        self.log.clear_log()

    def _marks_only(self):
        return self.fmt_action.currentIndex() == 1

    @property
    def fmt(self):
        return self._marks_format if self._marks_only() else self._sheet_format

    def _target_size_pt(self):
        """Chosen target size (w_pt, h_pt), or None for the source size."""
        return self.fmt.target_size_pt()

    def _apply_format(self):
        """React to Format / custom-size / action changes."""
        size = self._target_size_pt()
        self.fmt.landscape.setVisible(size is not None)
        if self._marks_only():
            self._update_preview()
            return
        self.sync_cb.setChecked(False)
        if size is None:
            self._sheet_target = ("size", None)
            self._cancel_geometry_read()
            for field in self._crop_edges.fields:
                with QSignalBlocker(field):
                    field.setValue(0)
            self._update_preview()
        else:
            self._set_margins_for_size(*size)

    def _set_margins_for_size(self, tw, th):
        """Set the four crop margins so the page is cropped/extended to (tw, th)."""
        # Run and preview must already see the chosen output size if the
        # operator presses Ausführen before the background geometry read lands.
        self._sheet_target = ("size", (tw, th))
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
            self._display_margins(self._effective_margins_pt(pw, ph))
            self._pending_target = None
            self._update_preview()

        self._with_page_dimensions(source, apply)

    def _display_margins(self, edges):
        # A preset or a percentage is authoritative. The rounded millimetres
        # only become the requested margins once the operator edits an edge.
        for field, pts in zip((self.ct, self.cb2, self.cl2, self.cr), edges):
            with QSignalBlocker(field):
                field.setValue(pts / MM_TO_PT)

    def _with_page_dimensions(self, source, callback):
        """Read a cold page's geometry off the GUI thread before changing fields.

        A format or percentage edit once opened and loaded the page synchronously.
        On a complex page that can hold the entire tool UI for seconds, even
        though the required answer is only two numbers in the page tree.
        """
        self._cancel_geometry_read()
        self._pending_target = self._sheet_target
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
            callback(*(h, w) if is_quarter_turned(rot) else (w, h))

        def failed(error):
            if sip.isdeleted(self):
                return
            if self._geometry_generation == generation:
                self._geometry_job = None
                self._pending_target = None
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
        self._cancel_geometry_read()
        self._sheet_target = ("percent", val / 100)
        self.fmt.reset()
        self.fmt.landscape.hide()
        self.sync_cb.setChecked(False)
        self._placement.setCurrentIndex(self._placement.findData("fit"))
        self._update_preview()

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

    def _margins_mm(self):
        return (self.ct.value(), self.cb2.value(), self.cl2.value(), self.cr.value())

    def _manual_margin_edited(self, *_):
        # An explicit margin edit supersedes an in-flight format/percentage
        # read. Its callback must not overwrite what the operator just typed.
        self._sheet_target = ("size", None)
        self._cancel_geometry_read()
        self.fmt.reset()
        self.fmt.landscape.hide()
        self._update_preview()

    def _cancel_geometry_read(self):
        self._pending_target = None
        self._geometry_generation = getattr(self, '_geometry_generation', 0) + 1
        job = getattr(self, '_geometry_job', None)
        if job is not None:
            job.cancel()
        self._geometry_job = None

    def _effective_margins_pt(self, pw, ph):
        if self._marks_only():
            return (0, 0, 0, 0)
        return sheet_margins(pw, ph, self._sheet_target,
                             tuple(mm * MM_TO_PT for mm in self._margins_mm()))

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
                "CropBox": (0, 0, pw, ph), "BleedBox": bleed, "TrimBox": trim})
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
        if self.apply_all.isChecked():
            n_pages = len(positions)
        if n_pages > 1:
            self._sel_info.setText(f"{n_pages} {tr('Seiten')}")
        else:
            self._sel_info.setText(f"{tr('Seite')} {page_idx + 1}")

        if not drawing and self._marks_only() and self._target_size_pt() is None:
            # "Nur Schnittmarken setzen" needs a size to centre the marks on —
            # picking the mode is not enough on its own. Silently falling
            # through to source size (no format, zero margins) used to run the
            # ordinary crop branch instead, at zero margins, and report
            # success on a file that was really just copied unchanged: no
            # marks, no error, nothing to say something was still needed.
            self.sheet.size_label.setText("—")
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
            size = ((raw_h, raw_w) if is_quarter_turned(source[2])
                    else (raw_w, raw_h))
        pw, ph = size

        t_pt, b_pt, l_pt, r_pt = ((0.0, 0.0, 0.0, 0.0) if drawing
                                    else self._effective_margins_pt(pw, ph))

        new_w = pw - l_pt - r_pt
        new_h = ph - t_pt - b_pt
        if new_w < 1. or new_h < 1.:
            # Same refusal the run makes — better than drawing a 1pt sliver.
            for section in self.sections:
                section.size_label.setText("—")
            return None, tr("Ränder zu groß — von der Seite bleibt nichts übrig.")
        if not drawing:
            self._sync_pct_display(new_w, new_h, pw, ph)
        press = None
        if not drawing and not self._marks_only():
            if self._sheet_target[1] is not None:
                self._display_margins((t_pt, b_pt, l_pt, r_pt))
            self.sheet.set_size(new_w, new_h)
            try:
                press = self._press_settings().layout(
                    new_w, new_h, pw, ph, (t_pt, b_pt, l_pt, r_pt))
            except ValueError as exc:
                self.bleed.size_label.setText("—")
                self.trim.size_label.setText("—")
                return None, str(exc)
            for section, box in zip((self.bleed, self.trim), press[:2]):
                section.set_size(box[2] - box[0], box[3] - box[1])
        elif not drawing:
            self.sheet.set_size(*self._target_size_pt())
        fit = min(avail_w / new_w, avail_h / new_h)
        cs = self._pane.page_scale(fit, zoom)
        cw_px = max(1, int(new_w * cs))
        ch_px = max(1, int(new_h * cs))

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
                                         source, page_idx, press)
        if drawing:
            pm = QPixmap.fromImage(image).scaled(
                cw_px, ch_px, Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation)
            self._set_crop_geometry(pm, pw, ph, source, page_idx)
            return pm, self._crop_preview_info(tr("Rechteck ziehen · Esc zum Abbrechen"))
        return self._render_sheet(image, pw, ph, new_w, new_h, cw_px, ch_px,
                                  press, sharp)

    def _render_sheet(self, image, pw, ph, width, height, px_w, px_h, press, sharp):
        sheet = (0, 0, width, height)
        if press is None:
            # Marks-only jobs stamp a centered target on the original sheet.
            tw, th = self._target_size_pt()
            x, y = (width - tw) / 2, (height - th) / 2
            marks = _crop_mark_segments([(x, y, x + tw, y + th)])
            bleed, trim = sheet, sheet
            placement = (1, 0, 0, 1, 0, 0)
        else:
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
        if press is None:
            info = f"✂ {tw / MM_TO_PT:.1f} × {th / MM_TO_PT:.1f} mm"
        else:
            boxes = {"CropBox": sheet, "BleedBox": bleed, "TrimBox": trim}
            if sheet == bleed == trim:
                painter.setPen(QPen(QColor(_TV['acc']), 2))
                painter.drawRect(screen(sheet).adjusted(1, 1, -1, -1))
                info = f"{width / MM_TO_PT:.1f} × {height / MM_TO_PT:.1f} mm"
                if abs(width - pw) > .01 or abs(height - ph) > .01:
                    info = f"{pw / MM_TO_PT:.1f} × {ph / MM_TO_PT:.1f} mm  →  {info}"
            else:
                paint_boxes(painter, screen(sheet), width, height, boxes)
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
        if self._marks_only() and self._target_size_pt() is None:
            raise ValueError(tr(
                "Bitte zuerst ein Format waehlen, um Schnittmarken zu setzen."))
        positions = None if self.apply_all.isChecked() else frozenset(
            pos for pos, _ in self._get_target_pages())
        if positions is not None and not positions:
            raise ValueError(tr("Keine Seiten ausgewaehlt."))
        margins = tuple(mm * MM_TO_PT for mm in self._margins_mm())
        if self._marks_only():
            settings = None
            target = ("size", self._target_size_pt())
        else:
            settings = self._press_settings()
            target = self._sheet_target
        out = self.save_pdf("PDF speichern als")
        if not out:
            raise ValueError(tr("Kein Ausgabepfad."))

        def done(count):
            self.open_result(out, os.path.basename(out))
            if settings is None:
                width, height = target[1]
                self.log.log(tr("Schnittmarken auf {p0} Seite(n) gesetzt ({p1:.0f}×{p2:.0f} mm).")
                             .format(p0=count, p1=width / MM_TO_PT, p2=height / MM_TO_PT))
            else:
                self.log.log(tr('{p0} Seite(n) bearbeitet.').format(p0=count))

        self.run_async(lambda report: write_press_boxes(
            src_path, out, positions, margins, target, settings, report), done)
