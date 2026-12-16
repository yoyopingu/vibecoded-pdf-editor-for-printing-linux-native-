"""
Zuschneiden / Skalieren — set the sheet size, crop inside it, fit the artwork,
set bleed and finished trim, and add cut marks. Shows the sheet it will produce.
"""
import os
from tools.render.caches import _FullPageCache, cached_screen_page
from tools.render.queue import _ThumbSignals, _ThumbTask, _render_queue, _thumb_render_width
from tools.theme import INK, PAPER, _TV, _register_themed
from PyQt6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QHBoxLayout, QLabel,
                             QPushButton, QSpinBox, QSplitter, QVBoxLayout, QWidget)
from PyQt6.QtCore import Qt, QEvent, QRectF, QPointF, QSignalBlocker
from PyQt6.QtGui import QColor, QPainter, QPen, QPixmap
from PyQt6 import sip
from tools.app_state import AppState
from tools._base import BasePanel
from tools.i18n import tr
from tools.pagebox import is_quarter_turned, transform_rect
from tools.panels._shared import MM_TO_PT, PaperFormatSelector, PreviewPane, PreviewPageBar
from tools.panels._crop_controls import BoxSection, Insets, field_pair, measurement
from tools.panels._press_boxes import PressBoxes, resolve_sheet, write_press_boxes
from tools.panels.nup import NUpSettings, _nup_sheet_count, _nup_sheet_pages, write_nup
from tools.render.placeholder import paint_page_number
from tools.render.region import cached_page_size_pt, page_size_pt
from tools.jobs import submit
from tools.viewer.box_overlay import paint_boxes


# ══════════════════════════════════════════════════════════════════════════════
# CROP / RESIZE
# ══════════════════════════════════════════════════════════════════════════════
class CropResizePanel(BasePanel):
    TITLE         = "Zuschneiden / Skalieren"
    SUBTITLE      = ""
    RUN_LABEL     = "Ausfuehren"

    def __init__(self, parent=None):
        self._media_target = None
        self._crop_target = None
        self._preview_signals = _ThumbSignals()
        self._preview_signals.ready.connect(self._on_preview_image_ready)
        self._preview_gen = 0
        self._preview_task = None
        self._preview_task_key = None
        self._preview_meta_job = None
        self._preview_meta_key = None
        self._preview_meta_error = None
        self._grid_tasks = {}
        self._grid_signals = _ThumbSignals()
        self._grid_signals.ready.connect(self._grid_image_ready)
        self._single_margins = (0, 0, 0, 0)
        self._nup_margins = (5, 5, 5, 5)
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
        self._page_bar = PreviewPageBar('Seite')
        self._page_bar.valueChanged.connect(self._show_preview_page)
        self._page_status = QLabel()
        self._page_status.setObjectName('dimLabel')
        self._pane.add_navigation(self._page_bar, self._page_status)
        self._clear_navigation()
        right_l.addWidget(self._pane)

        self._tool_splitter = splitter
        _register_themed(self)
        self._apply_theme()
        splitter.addWidget(right_w)
        splitter.setStretchFactor(0, 0); splitter.setStretchFactor(1, 1)
        splitter.setSizes([400, 800])
        outer.addWidget(splitter, 1)
        AppState.get().pdf_changed.connect(self._document_changed)
        AppState.get().current_page_changed.connect(self._source_page_changed)

    def _update_preview(self):
        # Bridge for this panel's widget-value connections; the pane owns the
        # actual render flow and calls back into _render_preview().
        self._pane.refresh()

    def _document_changed(self, *_):
        self._cancel_preview_work()
        self._preview_index = 0
        self._sheet_index = 0
        for section in self.sections:
            section.size_label.setText("—")
        self._clear_navigation()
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

    def _clear_navigation(self):
        if self.nup_enabled.isChecked():
            self._set_sheet_range(0)
        else:
            self._set_page_range([], 0)

    def _set_sheet_range(self, total):
        self._sheet_index = min(self._sheet_index, max(0, total - 1))
        with QSignalBlocker(self._page_bar):
            self._page_bar.setRange(0, max(0, total - 1))
            self._page_bar.setValue(self._sheet_index)
        self._page_bar.setEnabled(total > 1)
        self._pane.set_page_total(total)
        self._page_status.setText(tr("Blatt {p0} / {p1}").format(
            p0=self._sheet_index + 1 if total else 0, p1=total))

    def _nup_reference(self, positions):
        current = AppState.get().current_page
        return current if current in positions else positions[0]

    def _source_page_changed(self, page):
        if not self.nup_enabled.isChecked():
            return
        positions = self._preview_positions()
        if page in positions:
            position = positions.index(page)
            settings = self._nup_settings()
            if settings.order == 0:
                self._sheet_index = position // settings.cells
            elif settings.order == 1:
                self._sheet_index = position
            else:
                self._sheet_index = position % _nup_sheet_count(
                    len(positions), settings.cells, settings.order)
            self._update_preview()

    def _show_preview_page(self, index):
        if self.nup_enabled.isChecked():
            self._sheet_index = index
            self._pane.refresh()
            return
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
        self._page_bar.setValue(self._page_bar.value() + direction)

    def build_ui(self, layout):
        self.media = BoxSection(tr("Papierformat"), "MediaBox", tr("Blattgröße"))
        self.sheet = BoxSection(tr("Beschnitt"), "BleedBox")
        self.trim = BoxSection(tr("Endformat"), "TrimBox")
        self.sections = (self.media, self.sheet, self.trim)
        self.nup = BoxSection(tr("N-Up Layout"), "")
        self._section_group = QButtonGroup(self)
        for section in (*self.sections, self.nup):
            self._section_group.addButton(section.button)
            layout.addWidget(section)
        self.media.button.setChecked(True)

        self._build_sheet_controls()
        self._build_media_controls()
        self._build_trim_controls()
        self._build_nup_controls()
        for selector in (self._crop_format, self._media_format, self._trim_format):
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

        self._crop_format.changed.connect(self._crop_format_changed)
        self._crop_scale.currentIndexChanged.connect(self._update_preview)
        self._crop_edges.changed.connect(self._manual_margin_edited)
        self._media_format.changed.connect(self._media_changed)
        self._media_pct.valueChanged.connect(self._on_media_pct_edited)
        self._trim_format.changed.connect(self._trim_format_changed)
        self._trim_insets.changed.connect(self._update_preview)
        self._press_marks.toggled.connect(self._update_preview)
        self.apply_all.toggled.connect(self._update_preview)

    def _build_sheet_controls(self):
        self._crop_format = PaperFormatSelector(
            before=[tr("Unverändert"), tr("Wie Blattgröße")])
        self.sheet.form.addWidget(self._crop_format)
        self._crop_scale = QComboBox()
        self._crop_scale.setAccessibleName(tr("Inhalt skalieren"))
        for label, key in (
            (tr("Proportional skalieren"), "fit"),
            (tr("Skalieren und beschneiden"), "cut"),
            (tr("Skalieren und strecken"), "stretch"),
        ):
            self._crop_scale.addItem(label, key)
        self._crop_scale.setToolTip(tr("Wie der Seiteninhalt in die gewählte BleedBox eingepasst wird."))
        self._crop_scale.setCurrentIndex(self._crop_scale.findData("fit"))
        self._crop_scale.setEnabled(False)
        scale_row = QWidget()
        scale = QHBoxLayout(scale_row)
        scale.setContentsMargins(0, 0, 0, 0)
        scale.addWidget(QLabel(tr("Inhalt skalieren")))
        scale.addWidget(self._crop_scale, 1)
        self.sheet.form.addWidget(scale_row)

    def _build_nup_controls(self):
        self._sheet_index = 0
        self.nup_enabled = QCheckBox(tr("Mehrere Seiten pro Blatt"))
        self.nup.form.addWidget(self.nup_enabled)
        self.nup_options = QWidget()
        options = QVBoxLayout(self.nup_options)
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(6)
        self.src_combo = QComboBox()
        self.src_combo.addItems([tr("Alle Seiten der Reihe nach"),
                                 tr("Jede Seite wiederholt (ein Blatt je Seite)"),
                                 tr("Schneiden und Stapeln (einseitig)")])
        self.src_combo.setAccessibleName(tr("Reihenfolge der Quellseiten"))
        self.src_combo.setToolTip(tr(
            "Schneiden und Stapeln: Einseitig drucken, Blattreihenfolge beibehalten, "
            "schneiden und die Stapel zeilenweise von links nach rechts "
            "aufeinanderlegen (erster Stapel oben)."))
        options.addWidget(self.src_combo)
        self.cols, self.rows = QSpinBox(), QSpinBox()
        for field in (self.cols, self.rows):
            field.setRange(1, 10)
            field.setValue(2)
            field.setKeyboardTracking(False)
            field.valueChanged.connect(self._nup_changed)
        options.addLayout(field_pair((tr("Spalten"), tr("Zeilen")), (self.cols, self.rows)))
        labels = (tr("Horizontaler Abstand"), tr("Vertikaler Abstand"))
        self.gap_h, self.gap_v = (measurement(label) for label in labels)
        for field in (self.gap_h, self.gap_v):
            field.setValue(3)
        options.addLayout(field_pair(labels, (self.gap_h, self.gap_v)))
        self.link_gaps = QCheckBox(tr("Beide Abstände gleich"))
        self.link_gaps.toggled.connect(self._gap_link_changed)
        self.gap_h.valueChanged.connect(self._gap_link_changed)
        self.gap_v.valueChanged.connect(self._update_preview)
        options.addWidget(self.link_gaps)
        self.crop_marks = QCheckBox(tr("Schnittmarken je Motiv"))
        self.crop_marks.toggled.connect(self._update_preview)
        options.addWidget(self.crop_marks)
        self.nup.form.addWidget(self.nup_options)
        self.nup_options.hide()
        self.nup.size_label.setText(tr("Aus"))
        self.src_combo.currentIndexChanged.connect(self._nup_changed)
        self.nup_enabled.toggled.connect(self._nup_toggled)

    def _nup_toggled(self, enabled):
        self._cancel_preview_work()
        self.nup_options.setVisible(enabled)
        from_edges = tuple(field.value() for field in self._crop_edges.fields)
        if enabled:
            self._single_margins = from_edges
            to_edges = self._nup_margins
        else:
            self._nup_margins = from_edges
            to_edges = self._single_margins
        if self.sync_cb.isChecked() and len(set(to_edges)) > 1:
            with QSignalBlocker(self.sync_cb):
                self.sync_cb.setChecked(False)
            self._crop_edges.sync_fields()
        for field, value in zip(self._crop_edges.fields, to_edges):
            with QSignalBlocker(field):
                field.setMinimum(0 if enabled else -2000)
                field.setValue(value)
        self._media_format.set_first_special(
            tr("Wie Quellseite × Raster  (automatisch)") if enabled else tr("Wie Vorlage"))
        self._press_marks.setText(tr("Schnittmarken für das Blatt") if enabled
                                  else tr("Schnittmarken hinzufügen"))
        self.apply_all.setToolTip(
            tr("Ohne Auswahl werden alle Seiten angeordnet.") if enabled else "")
        self._crop_hint.setText(
            tr("Ränder innerhalb der BleedBox, außerhalb des Rasters.") if enabled
            else tr("+ schneidet ab, − erweitert das Papier."))
        self._media_pct.setToolTip(
            tr("Skaliert die automatische Rastergröße.") if enabled
            else tr("Skaliert die Blattgröße relativ zur Ausgangsseite."))
        # Original-size placement is useful for imposed pages, which must
        # fit their cells without shrinking. Single-page mode already
        # leaves artwork at 100% via the unchanged BleedBox choice.
        with QSignalBlocker(self._crop_scale):
            if enabled:
                self._crop_scale.addItem(tr("Quellseiten in Originalgröße (100 %)"), "actual")
            else:
                index = self._crop_scale.findData("actual")
                if self._crop_scale.currentIndex() == index:
                    self._crop_scale.setCurrentIndex(0)
                self._crop_scale.removeItem(index)
        self._crop_scale.setEnabled(enabled or self._crop_target is not None)
        self._crop_scale.setToolTip(
            tr("Wie der Seiteninhalt in das Rasterfeld eingepasst wird.") if enabled
            else tr("Wie der Seiteninhalt in die gewählte BleedBox eingepasst wird."))
        self._page_bar.setAccessibleName(tr("Blatt") if enabled else tr("Seite"))
        self._pane.navigation.page.setAccessibleName(self._page_bar.accessibleName())
        self._nup_changed()

    def _gap_link_changed(self, *_):
        linked = self.link_gaps.isChecked()
        self.gap_v.setEnabled(not linked)
        if linked:
            with QSignalBlocker(self.gap_v):
                self.gap_v.setValue(self.gap_h.value())
        self._update_preview()

    def _nup_changed(self):
        self._sheet_index = 0
        self.nup.size_label.setText(f"{self.cols.value()} × {self.rows.value()}"
                                    if self.nup_enabled.isChecked() else tr("Aus"))
        self._update_preview()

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
        self._media_pct.setToolTip(tr("Skaliert die Blattgröße relativ zur Ausgangsseite."))
        self._crop_edges = Insets(tr("Ränder"), signed=True)
        self.cl2, self.ct, self.cr, self.cb2 = self._crop_edges.fields
        self.sync_cb = self._crop_edges.link
        self.media.form.addWidget(self._crop_edges)
        self._crop_hint = QLabel(tr("+ schneidet ab, − erweitert das Papier."))
        self._crop_hint.setObjectName("dimLabel")
        self._crop_hint.setWordWrap(True)
        self.media.form.addWidget(self._crop_hint)

    def _build_trim_controls(self):
        self._trim_format = PaperFormatSelector(before=[tr("Abstände zur BleedBox")])
        self.trim.form.addWidget(self._trim_format)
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

    def _crop_format_changed(self):
        """React to BleedBox format changes."""
        special = self._crop_format.special()
        size = self._crop_format.target_size_pt()
        if special == tr("Wie Blattgröße"):
            # The sheet itself is the BleedBox area; the content scaling mode
            # decides how the page is fitted into it.
            self._crop_target = ("media", None)
        elif size is not None:
            self._crop_target = ("size", size)
        else:
            self._crop_target = None
        self._crop_format.landscape.setVisible(size is not None)
        self._crop_scale.setEnabled(self.nup_enabled.isChecked() or self._crop_target is not None)
        self._update_preview()

    def _crop_scale_mode(self):
        if self._crop_target is None:
            return None
        return self._crop_scale.currentData()

    def _show_media_margins(self, edges):
        if self.sync_cb.isChecked() and max(edges) - min(edges) >= .005 * MM_TO_PT:
            # A preset can give each axis a different margin. Show both
            # before the operator uses them as the starting point for a cut.
            with QSignalBlocker(self.sync_cb):
                self.sync_cb.setChecked(False)
        for field, pts in zip((self.ct, self.cb2, self.cl2, self.cr), edges):
            mm = pts / MM_TO_PT
            with QSignalBlocker(field):
                field.setMinimum(min(field.minimum(), mm))
                field.setMaximum(max(field.maximum(), mm))
                field.setValue(mm)
        self._crop_edges.sync_fields()

    def _trim_format_changed(self):
        manual = self._trim_format.target_size_pt() is None
        self._trim_insets.setVisible(manual)
        self._trim_format.landscape.setVisible(not manual)
        self._update_preview()

    def _press_settings(self):
        trim_size = self._trim_format.target_size_pt()
        return PressBoxes(
            bleed=(0.0, 0.0, 0.0, 0.0),
            trim=self._trim_insets.points() if trim_size is None else (0.0, 0.0, 0.0, 0.0),
            placement="actual",
            offset=(0.0, 0.0),
            marks=self._press_marks.isChecked(),
            trim_size=trim_size,
            crop_scale=None if self.nup_enabled.isChecked() else self._crop_scale_mode())

    def _show_log(self):
        self.log.setVisible(not self.log.document().isEmpty())

    def eventFilter(self, obj, event):
        if obj is getattr(self, "stop_btn", None) and event.type() in (
                QEvent.Type.ShowToParent, QEvent.Type.HideToParent):
            self._reset.setVisible(self.stop_btn.isHidden())
        return super().eventFilter(obj, event)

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

    def _cancel_preview_image(self):
        # The shared queue can still be drawing the previous tool after this
        # panel is hidden. Do not let that obsolete page delay the new view.
        if self._preview_task is not None:
            self._preview_task.cancel()
            self._preview_gen += 1
        self._preview_task = None
        self._preview_task_key = None

    def _cancel_preview_work(self):
        self._cancel_preview_image()
        self._cancel_grid_rasters()
        if self._preview_meta_job is not None:
            self._preview_meta_job.cancel()
        self._preview_meta_job = None
        self._preview_meta_key = None
        self._preview_meta_error = None

    def _cancel_grid_rasters(self):
        for task in self._grid_tasks.values():
            task.cancel()
        self._grid_tasks.clear()

    def hideEvent(self, event):
        self._cancel_preview_work()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._cancel_preview_work()
        super().closeEvent(event)

    def _reset_values(self):
        self.nup_enabled.setChecked(False)
        self._nup_margins = (5, 5, 5, 5)
        self.link_gaps.setChecked(False)
        for field in (self.cols, self.rows):
            field.setValue(2)
        for field in (self.gap_h, self.gap_v):
            field.setValue(3)
        self.src_combo.setCurrentIndex(0)
        self.crop_marks.setChecked(False)
        self._media_target = None
        self._crop_target = None
        for selector in (self._crop_format, self._media_format, self._trim_format):
            with QSignalBlocker(selector):
                selector.reset()
                selector.landscape.setChecked(False)
                selector.landscape.hide()
        with QSignalBlocker(self._media_pct):
            self._media_pct.setValue(100)
        with QSignalBlocker(self._crop_scale):
            self._crop_scale.setCurrentIndex(self._crop_scale.findData("fit"))
        self._crop_scale.setEnabled(False)
        for editor in (self._crop_edges, self._trim_insets):
            editor.link.setChecked(False)
            for field in editor.fields:
                with QSignalBlocker(field):
                    field.setValue(0)
        self._press_marks.setChecked(False)
        self.media.button.setChecked(True)
        self._trim_format_changed()
        self._update_preview()
        self.log.clear_log()

    def _media_changed(self):
        """React to MediaBox format / custom-size / orientation changes."""
        size = self._media_format.target_size_pt()
        self._media_target = ("size", size) if size is not None else None
        self._media_format.landscape.setVisible(size is not None)
        if size is None and not self.nup_enabled.isChecked():
            for field in self._crop_edges.fields:
                with QSignalBlocker(field):
                    field.setValue(0)
            self._crop_edges.sync_fields()
        elif not self.nup_enabled.isChecked():
            source = self._current_preview_size()
            if source is not None:
                self._sync_media_fields(*source)
        self._update_preview()

    def _sync_media_fields(self, pw, ph):
        margins = tuple(mm * MM_TO_PT for mm in self._margins_mm())
        width, height, edges = resolve_sheet(pw, ph, margins, self._media_target)
        self._sync_media_pct(width, height, pw, ph)
        if self._media_target is not None:
            self._show_media_margins(edges)
        return width, height, edges

    def _on_media_pct_edited(self, val):
        """Scale the MediaBox relative to the source page by a percentage.

        The width/height fields and standard-format choice are the same
        instruction in other units; the percentage readout tracks any of them.
        """
        self._media_target = ("percent", val / 100.0)
        self._media_format.landscape.setVisible(True)
        with QSignalBlocker(self._media_format.landscape):
            self._media_format.landscape.setChecked(False)
        size = self._current_preview_size()
        if size is not None and not self.nup_enabled.isChecked():
            self._sync_media_fields(*size)
        self._update_preview()

    def _current_preview_size(self):
        pdf_path = AppState.get().current_pdf
        if not pdf_path or not os.path.isfile(pdf_path):
            return None
        page_idx = self._preview_position(self._preview_positions())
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

    def _preview_position(self, positions):
        state = AppState.get()
        if not positions:
            return 0
        if not state.page_model.selected and not self.apply_all.isChecked():
            return max(0, min(state.current_page, len(positions) - 1))
        return positions[min(self._preview_index, len(positions) - 1)]

    def _manual_margin_edited(self, *_):
        if self._media_target is not None and not self.nup_enabled.isChecked():
            self._media_target = None
            with QSignalBlocker(self._media_format):
                self._media_format.reset()
                self._media_format.landscape.hide()
        self._update_preview()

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

    def _request_preview_sizes(self, sources):
        key = tuple(sorted({source[:2] for source in sources}))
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

        def measure(job):
            for path, index in key:
                if job.cancelled:
                    return
                page_size_pt(path, index)

        # Metadata first: a complex content stream must not keep the numbered
        # sheet at a guessed aspect ratio while the shared render queue draws.
        self._preview_meta_job = submit(
            measure, owner=self,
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

    def _grid_image_ready(self, *_):
        if not sip.isdeleted(self) and self.nup_enabled.isChecked():
            self._pane.refresh()

    def _grid_image(self, source, size, async_load):
        # Fixed preview resolution per source so resizing and zooming the
        # sheet do not send a new render for every cell.
        pw, ph = size
        scale = min(800 / max(pw, ph), 2)
        wanted = max(1, int(scale * pw))
        image, sharp = cached_screen_page(*source, wanted)
        if sharp:
            task = self._grid_tasks.pop(source, None)
            if task is not None:
                task.cancel()
            return image
        task = self._grid_tasks.get(source)
        if task is not None and not task._active and image is not None:
            # A failed raster may be cached as a numbered fallback. Keep its
            # pixels until this sheet changes instead of retrying every paint.
            return image
        if task is None or not task._active:
            width = ph if is_quarter_turned(source[2]) else pw
            task = _ThumbTask(0, 0, *source, _thumb_render_width(int(width * scale)),
                              self._grid_signals if async_load else None)
            if async_load:
                self._grid_tasks[source] = task
                _render_queue.submit(task, 0)
            else:
                task.run()
                image, _ = cached_screen_page(*source, wanted)
        return image

    def _nup_settings(self):
        return NUpSettings(
            self.cols.value(), self.rows.value(), self.src_combo.currentIndex(),
            tuple(mm * MM_TO_PT for mm in self._margins_mm()),
            (self.gap_h.value() * MM_TO_PT, self.gap_v.value() * MM_TO_PT),
            self._media_target, self._crop_target, self._press_settings(),
            self._crop_scale.currentData(), self.crop_marks.isChecked())

    def _render_nup(self, pdf_path, avail_w, avail_h, zoom, async_load):
        positions = self._preview_positions()
        settings = self._nup_settings()
        total = _nup_sheet_count(len(positions), settings.cells, settings.order)
        self._set_sheet_range(total)
        self._sel_info.setText(tr("{p0} Seiten").format(p0=len(positions)))
        if not total:
            return None, tr("Keine Seiten ausgewaehlt.")
        pages = _nup_sheet_pages(len(positions), settings.cells, settings.order, self._sheet_index)
        sources = [self._preview_source(pdf_path, positions[i]) if i is not None else None
                   for i in pages]
        representative = self._preview_source(pdf_path, self._nup_reference(positions))
        visible = set(sources) - {None}
        # Drop queued work for cells that have scrolled off the sheet.
        for source in self._grid_tasks.keys() - visible:
            self._grid_tasks.pop(source).cancel()
        sizes = {source: self._known_preview_size(source) for source in visible | {representative}}
        missing = {source for source, size in sizes.items() if min(size) <= 0}
        if missing:
            if async_load:
                key = tuple(sorted({source[:2] for source in missing}))
                if self._preview_meta_error is not None and self._preview_meta_error[0] == key:
                    return None, tr("Vorschau: {p0}").format(p0=self._preview_meta_error[1])
                self._request_preview_sizes(missing)
            else:
                for source in missing:
                    w, h = page_size_pt(*source[:2])
                    sizes[source] = (h, w) if is_quarter_turned(source[2]) else (w, h)

        reference_size = sizes[representative]
        if min(reference_size) > 0:
            width, height = settings.sheet_size(*reference_size)
            self._sync_media_pct(width, height, *settings.auto_size(*reference_size))
        elif settings.media_target is not None and settings.media_target[0] == "size":
            width, height = settings.media_target[1]
        else:
            # Even before the reference page's dimensions are known, keep
            # every occupied slot identifiable on the numbered sheet.
            return self._pending_nup_grid(avail_w, avail_h, settings, sources)

        self.media.set_size(width, height)
        try:
            layout = settings.layout(width, height)
            pieces = []
            for source, slot in zip(sources, layout.slots):
                if source is None:
                    continue
                size = sizes[source]
                rect = layout.page_rect(size, slot) if min(size) > 0 else None
                pieces.append((source, slot, rect))
        except ValueError as exc:
            self.sheet.size_label.setText("—")
            self.trim.size_label.setText("—")
            return None, str(exc)
        bleed, trim, _ = layout.press
        self.sheet.set_size(bleed[2] - bleed[0], bleed[3] - bleed[1])
        self.trim.set_size(trim[2] - trim[0], trim[3] - trim[1])
        cs = self._pane.page_scale(min(avail_w / width, avail_h / height), zoom)
        result = QPixmap(max(1, int(width * cs)), max(1, int(height * cs)))
        result.fill(QColor(PAPER))
        sx, sy = result.width() / width, result.height() / height
        pending = False
        page_rects = []
        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        def screen(box):
            x0, y0, x1, y1 = box
            return QRectF(x0 * sx, (height - y1) * sy, (x1 - x0) * sx, (y1 - y0) * sy)

        for slot in layout.slots:
            painter.setPen(QPen(QColor(_TV["border"]), 1, Qt.PenStyle.DotLine))
            painter.drawRect(screen(slot).adjusted(.5, .5, -.5, -.5))
        for source, slot, rect in pieces:
            image = None
            piece = slot
            if rect is not None:
                piece = layout.piece(rect, slot)
                page_rects.append(piece)
                image = self._grid_image(source, sizes[source], async_load)
            if image is None:
                pending = True
                paint_page_number(painter, screen(piece).toRect(), source[1])
            else:
                painter.setClipRect(screen(piece))
                painter.drawImage(screen(rect), image)
                painter.setClipping(False)
        # A full preview pixel stays legible at fit zoom. The PDF uses
        # the physical half-point stroke defined by the mark stream.
        painter.setPen(QPen(QColor(INK), max(1, .5 * sx)))
        for a, b, c, d in layout.marks(page_rects):
            painter.drawLine(round(a * sx), round((height - b) * sy),
                             round(c * sx), round((height - d) * sy))
        media = (0.0, 0.0, width, height)
        boxes = {}
        if bleed != media:
            boxes["BleedBox"] = bleed
        if trim != bleed:
            boxes["TrimBox"] = trim
        paint_boxes(painter, QRectF(result.rect()), width, height, boxes)
        painter.setPen(QPen(QColor(_TV["border"]), 1))
        painter.drawRect(0, 0, result.width() - 1, result.height() - 1)
        painter.end()
        info = f"{width / MM_TO_PT:.1f} × {height / MM_TO_PT:.1f} mm  ·  "
        info += tr("{p0}×{p1} = {p2} Plätze").format(
            p0=settings.cols, p1=settings.rows, p2=settings.cells)
        return result, f"{info}  ·  {tr('rendert …')}" if pending else info

    def _pending_nup_grid(self, avail_w, avail_h, settings, sources):
        side = max(1, min(avail_w, avail_h))
        result = QPixmap(side, side)
        result.fill(QColor(PAPER))
        painter = QPainter(result)
        w, h = result.width() / settings.cols, result.height() / settings.rows
        for i, source in enumerate(sources):
            if source is not None:
                row, col = divmod(i, settings.cols)
                target = QRectF(col * w, row * h, w, h)
                painter.setPen(QPen(QColor(_TV["border"]), 1, Qt.PenStyle.DotLine))
                painter.drawRect(target.adjusted(.5, .5, -.5, -.5))
                paint_page_number(painter, target.toRect(), source[1])
        painter.end()
        return result, tr("rendert …")

    def _pending_preview(self, avail_w, avail_h, zoom, source_index, sheet=None, press=None):
        if sheet is not None:
            media_w, media_h = sheet
            fit = self._pane.page_scale(
                min(avail_w / media_w, avail_h / media_h), zoom)
            width, height = max(1, int(media_w * fit)), max(1, int(media_h * fit))
        else:
            width, height = max(1, avail_w), max(1, avail_h)
        pm = QPixmap(width, height)
        pm.fill(QColor(PAPER))
        painter = QPainter(pm)
        paint_page_number(painter, pm.rect(), source_index)
        if press is not None:
            bleed, trim, _, _ = press
            media_box = (0.0, 0.0, media_w, media_h)
            paint_boxes(painter, QRectF(pm.rect()), media_w, media_h, {
                "MediaBox": media_box, "CropBox": media_box,
                "BleedBox": bleed, "TrimBox": trim})
        painter.end()
        return pm, tr('rendert …')

    def _render_preview(self, avail_w, avail_h, zoom, async_load=False):
        # The model resolves each displayed page to its source and rotation.
        # A preview needs no flattened PDF; require_pdf() still makes one for
        # the actual operation, where display order has to be written to disk.
        pdf_path = AppState.get().current_pdf
        if not pdf_path:
            self._sel_info.setText("")
            self._clear_navigation()
            return None, tr("Keine PDF geoeffnet")
        if not os.path.isfile(pdf_path):
            # Same distinction the run makes: a document is open, its file is
            # not there any more. "No PDF open" describes a different problem
            # and sends the operator to fix the wrong one.
            self._sel_info.setText("")
            self._clear_navigation()
            return None, tr("Datei nicht mehr auffindbar")
        if self.nup_enabled.isChecked():
            return self._render_nup(pdf_path, avail_w, avail_h, zoom, async_load)
        positions = self._preview_positions()
        model = AppState.get().page_model
        page_idx = self._preview_position(positions)
        if model is not None and not model.selected and not self.apply_all.isChecked():
            self._preview_index = page_idx
        self._set_page_range(positions, len(model.order) if model else 0)
        n_pages = len(positions) if self.apply_all.isChecked() or (model and model.selected) else 1
        if n_pages > 1:
            self._sel_info.setText(f"{n_pages} {tr('Seiten')}")
        else:
            self._sel_info.setText(f"{tr('Seite')} {page_idx + 1}")

        source = self._preview_source(pdf_path, page_idx)
        if self._preview_task_key is not None and self._preview_task_key[:3] != source:
            # Geometry reads also take the pdfium lock. Cancel the outgoing
            # raster before asking for the next page's dimensions.
            self._cancel_preview_image()
        size = self._known_preview_size(source)
        if size[0] <= 0 or size[1] <= 0:
            if async_load:
                for section in self.sections:
                    section.size_label.setText("—")
                error = self._preview_meta_error
                if error is not None and error[0] == (source[:2],):
                    return None, tr('Vorschau: {p0}').format(p0=error[1])
                self._request_preview_sizes((source,))
                target = self._media_target
                sheet = target[1] if target is not None and target[0] == "size" else None
                return self._pending_preview(avail_w, avail_h, zoom,
                                             source[1], sheet)
            raw_w, raw_h = page_size_pt(source[0], source[1])
            size = ((raw_h, raw_w) if is_quarter_turned(source[2])
                    else (raw_w, raw_h))
        pw, ph = size
        try:
            media_w, media_h, edges = self._sync_media_fields(pw, ph)
        except ValueError as exc:
            for section in self.sections:
                section.size_label.setText("—")
            return None, str(exc)
        self.media.set_size(media_w, media_h)
        try:
            press = self._press_settings().on_sheet(
                media_w, media_h, pw, ph, edges, self._crop_target)
        except ValueError as exc:
            self.sheet.size_label.setText("—")
            self.trim.size_label.setText("—")
            return None, str(exc)
        bleed_box, trim_box = press[:2]
        self.sheet.set_size(bleed_box[2] - bleed_box[0], bleed_box[3] - bleed_box[1])
        self.trim.set_size(trim_box[2] - trim_box[0], trim_box[3] - trim_box[1])
        fit = min(avail_w / media_w, avail_h / media_h)
        cs = self._pane.page_scale(fit, zoom)
        cw_px = max(1, int(media_w * cs))
        ch_px = max(1, int(media_h * cs))

        # A full viewer render or a page-manager thumbnail is already the same
        # source image this tool needs. Use either immediately. Only a display
        # size wider than every cached image calls for a new shared thumbnail.
        source_w = ph if is_quarter_turned(source[2]) else pw
        artwork_scale = max(press[2][0], press[2][3])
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
        else:
            self._cancel_preview_image()
        if image is None:
            return self._pending_preview(avail_w, avail_h, zoom, source[1],
                                         (media_w, media_h), press)
        return self._render_sheet(image, pw, ph, media_w, media_h, cw_px, ch_px,
                                  press, sharp)

    def _render_sheet(self, image, pw, ph, width, height, px_w, px_h, press,
                      sharp):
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
        boxes = {"MediaBox": media, "CropBox": media,
                 "BleedBox": bleed, "TrimBox": trim}
        if media == bleed == trim:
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
        if self.nup_enabled.isChecked():
            return self._run_nup(src_path)
        positions = None if self.apply_all.isChecked() else frozenset(
            pos for pos, _ in self._get_target_pages())
        if positions is not None and not positions:
            raise ValueError(tr("Keine Seiten ausgewaehlt."))
        margins = tuple(mm * MM_TO_PT for mm in self._margins_mm())
        settings = self._press_settings()
        media_target = self._media_target
        crop_target = self._crop_target
        out = self.save_pdf("PDF speichern als")
        if not out:
            raise ValueError(tr("Kein Ausgabepfad."))

        def done(count):
            self.open_result(out, os.path.basename(out))
            self.log.log(tr('{p0} Seite(n) bearbeitet.').format(p0=count))

        self.run_async(lambda report: write_press_boxes(
            src_path, out, positions, margins, media_target, crop_target,
            settings, report), done)

    def _run_nup(self, src_path):
        pages = self._preview_positions()
        if not pages:
            raise ValueError(tr("Keine Seiten ausgewaehlt."))
        representative = self._nup_reference(pages)
        settings = self._nup_settings()
        out = self.save_pdf("N-Up PDF speichern als")
        if not out:
            raise ValueError(tr("Kein Ausgabepfad."))

        def done(result):
            path, summary = result
            self.log.log(summary)
            self.open_result(path, os.path.basename(path))

        self.run_async(lambda report: write_nup(src_path, out, pages, representative,
                                                settings, report), done)
