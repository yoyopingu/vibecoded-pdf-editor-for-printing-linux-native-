# Code review inventory

This is the file-level checklist for the ongoing review; read it together with
[the review progress record](code-review-progress.md). It was created from the
source tree on 2026-12-24. An unchecked box means that a file-level systematic
review has not been recorded here. It does **not** mean the file was never
examined: the progress record describes many targeted earlier reviews and fixes.
No past work has been promoted to a complete review without evidence.

## How to use this inventory

- Before choosing work, reconcile this list against `rg --files -g '*.py' -g
  '!tests/**' -g '!build/**' -g '!dist/**'` and add or remove paths as needed.
  Record renames rather than silently transferring a completion mark.
- Pick an unchecked area by user impact and risk. Read the progress record and
  prior file notes before starting, so revisiting a file has a specific purpose.
  Follow cross-file dependencies even if that means briefly revisiting a file.
- Keep a box unchecked for a targeted fix or partial pass. In the progress
  record, identify the paths and behaviors actually examined, fixes, tests and
  remaining gaps. Only check a file after a systematic pass over its relevant
  behavior, edge cases, ownership and interactions; link the evidence in the
  progress record. A checked box is a dated review record, not a bug-free
  guarantee, and must be revisited after material changes.
- Review tests and non-Python assets along with their feature. The checklist
  below inventories application Python, not the whole repository: packaging,
  installation, configuration, translations, test infrastructure and external
  integrations also need deliberate review. Record their scope separately.
- Report completed and unchecked file counts as inventory counts only. Do not
  treat files, lines, commits or tests as a precise percentage of risk reviewed.

## Application Python files

### root

- [x] `main.py` — 2026-12-25, startup and translation pass.

### tools

- [x] `tools/__init__.py` — 2026-12-25, startup and translation pass.
- [x] `tools/_base.py` — 2026-12-25; see imposition and document ownership pass in progress record.
- [x] `tools/app.py` — 2026-12-25, startup and translation pass.
- [x] `tools/app_state.py` — 2026-12-24; see shared application-state pass in progress record.
- [x] `tools/colorspace.py` — 2026-12-25; see colour and ownership pass in progress record.
- [x] `tools/export.py` — 2026-12-25; see document pipeline pass in progress record.
- [x] `tools/ghostscript.py` — 2026-12-25; see document pipeline pass in progress record.
- [x] `tools/gui_release.py` — 2026-12-25, new; see worker signal ownership in progress record.
- [x] `tools/i18n.py` — 2026-12-25, startup and translation pass.
- [x] `tools/input_formats.py` — 2026-12-25; see colour and ownership pass in progress record.
- [x] `tools/jobs.py` — 2026-12-25; see shared infrastructure pass in progress record.
- [x] `tools/leased_render.py` — 2026-12-25; see colour and ownership pass in progress record.
- [x] `tools/logging_setup.py` — 2026-12-25; see shared infrastructure pass in progress record.
- [x] `tools/multi_open.py` — 2026-12-25; see document pipeline pass in progress record.
- [x] `tools/page_numbering.py` — 2026-12-24; see shared preview and numbering pass in progress record.
- [x] `tools/pagebox.py` — 2026-12-25; see page boxes, guides and theme pass in progress record.
- [x] `tools/pageverify.py` — 2026-12-24; see conversion-verification pass in progress record.
- [x] `tools/paper.py` — 2026-12-25; see document pipeline pass in progress record.
- [x] `tools/pdf_access.py` — 2026-12-25; see shared infrastructure pass in progress record.
- [x] `tools/pdf_text.py` — 2026-12-25; see text editing, plugins and preflight pass in progress record.
- [x] `tools/plugin_manager.py` — 2026-12-25; see text editing, plugins and preflight pass in progress record.
- [x] `tools/preview_status.py` — 2026-12-24; see shared preview and numbering pass in progress record.
- [x] `tools/publish.py` — 2026-12-25, new; see print dialog and spooler pass in progress record.
- [x] `tools/scrollbar.py` — 2026-12-25; see viewer controls pass in progress record.
- [x] `tools/source_lifetime.py` — 2026-12-25; see colour and ownership pass in progress record.
- [x] `tools/temp_ownership.py` — 2026-12-25; see colour and ownership pass in progress record.
- [x] `tools/theme.py` — 2026-12-25; see page boxes, guides and theme pass in progress record.
- [x] `tools/thumbnail_size.py` — 2026-12-24; see shared preview and numbering pass in progress record.

### tools/panels

- [x] `tools/panels/__init__.py` — 2026-12-25, startup and translation pass.
- [x] `tools/panels/_colour.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.
- [x] `tools/panels/_crop_controls.py` — 2026-12-25; see page preparation and sidebar output pass in progress record.
- [x] `tools/panels/_cropmarks.py` — 2026-12-24; see placeholder and crop-mark pass in progress record.
- [x] `tools/panels/_icc.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.
- [x] `tools/panels/_images.py` — 2026-12-25; see prepress image and imposition pass in progress record.
- [x] `tools/panels/_imposition.py` — 2026-12-25; see prepress image and imposition pass in progress record.
- [x] `tools/panels/_prepress.py` — 2026-12-25; see print content, OCR and prepress verification pass in progress record.
- [x] `tools/panels/_press_boxes.py` — 2026-12-25; see page preparation and sidebar output pass in progress record.
- [x] `tools/panels/_shared.py` — 2026-12-25; see layout preview pass in progress record.
- [x] `tools/panels/_verify.py` — 2026-12-25; see print content, OCR and prepress verification pass in progress record.
- [x] `tools/panels/colour_profile.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.
- [x] `tools/panels/compress.py` — 2026-12-25; see page preparation and sidebar output pass in progress record.
- [x] `tools/panels/crop_resize.py` — 2026-12-25; see layout preview pass in progress record.
- [x] `tools/panels/export_file.py` — 2026-12-25; see page preparation and sidebar output pass in progress record.
- [x] `tools/panels/forms.py` — 2026-12-25; see forms, booklet and window controls pass in progress record.
- [x] `tools/panels/grayscale.py` — 2026-12-25; see grayscale, N-up and canvas pass in progress record.
- [x] `tools/panels/impose.py` — 2026-12-25; see forms, booklet and window controls pass in progress record.
- [x] `tools/panels/nup.py` — 2026-12-25; see grayscale, N-up and canvas pass in progress record.
- [x] `tools/panels/ocr.py` — 2026-12-25; see print content, OCR and prepress verification pass in progress record.
- [x] `tools/panels/page_numbers.py` — 2026-12-25; see page preparation and sidebar output pass in progress record.
- [x] `tools/panels/pdfx.py` — 2026-12-25; see PDF/X and merge view pass in progress record.
- [x] `tools/panels/preflight.py` — 2026-12-25; see text editing, plugins and preflight pass in progress record.

### tools/printing

- [x] `tools/printing/__init__.py` — 2026-12-25, startup and translation pass.
- [x] `tools/printing/content.py` — 2026-12-25; see print content, OCR and prepress verification pass in progress record.
- [x] `tools/printing/dialog.py` — 2026-12-25; see print dialog and spooler pass in progress record.
- [x] `tools/printing/handling.py` — 2026-12-25; see imposition and document ownership pass in progress record.
- [x] `tools/printing/job.py` — 2026-12-25, new; see print dialog and spooler pass in progress record.
- [x] `tools/printing/prefs.py` — 2026-12-25; see printer preferences pass in progress record.
- [x] `tools/printing/preview.py` — 2026-12-25, print preview, window and manager pass.
- [x] `tools/printing/progress.py` — 2026-12-25; see document pipeline pass in progress record.
- [x] `tools/printing/spool.py` — 2026-12-25; see print dialog and spooler pass in progress record.

### tools/render

- [x] `tools/render/__init__.py` — 2026-12-25, startup and translation pass.
- [x] `tools/render/caches.py` — 2026-12-25; see shared infrastructure pass in progress record.
- [x] `tools/render/document_cache.py` — 2026-12-25; see shared infrastructure pass in progress record.
- [x] `tools/render/form_appearances.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.
- [x] `tools/render/images.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.
- [x] `tools/render/placeholder.py` — 2026-12-24; see placeholder and crop-mark pass in progress record.
- [x] `tools/render/queue.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.
- [x] `tools/render/raster.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.
- [x] `tools/render/region.py` — 2026-12-25; see render pipeline and colour-tool pass in progress record.

### tools/shell

- [x] `tools/shell/__init__.py` — 2026-12-25, startup and translation pass.
- [x] `tools/shell/crash_report.py` — 2026-12-25; see crash-report dialog pass in progress record.
- [x] `tools/shell/inputs.py` — 2026-12-25; see launch and input pass in progress record.
- [x] `tools/shell/instance.py` — 2026-12-25; see launch and input pass in progress record.
- [x] `tools/shell/settings.py` — 2026-12-25; see prepress settings pass in progress record.
- [x] `tools/shell/style.py` — 2026-12-25; see page boxes, guides and theme pass in progress record.
- [x] `tools/shell/titlebar.py` — 2026-12-25; see forms, booklet and window controls pass in progress record.
- [x] `tools/shell/window.py` — 2026-12-25, print preview, window and manager pass.

### tools/viewer

- [x] `tools/viewer/__init__.py` — 2026-12-25, startup and translation pass.
- [x] `tools/viewer/box_overlay.py` — 2026-12-25; see viewer controls pass in progress record.
- [x] `tools/viewer/canvas.py` — 2026-12-25; see grayscale, N-up and canvas pass in progress record.
- [x] `tools/viewer/dimensions.py` — 2026-12-25; see viewer controls pass in progress record.
- [x] `tools/viewer/document_tabs.py` — 2026-12-25; see forms, booklet and window controls pass in progress record.
- [x] `tools/viewer/manage.py` — 2026-12-25, print preview, window and manager pass.
- [x] `tools/viewer/merge.py` — 2026-12-25; see PDF/X and merge view pass in progress record.
- [x] `tools/viewer/model.py` — 2026-12-25; see document pipeline pass in progress record.
- [x] `tools/viewer/navigation.py` — 2026-12-25; see viewer controls pass in progress record.
- [x] `tools/viewer/page_grid.py` — 2026-12-25, print preview, window and manager pass.
- [x] `tools/viewer/panel.py` — 2026-12-25; see viewer host and single-page pass in progress record.
- [x] `tools/viewer/rulers.py` — 2026-12-25; see page boxes, guides and theme pass in progress record.
- [x] `tools/viewer/scrollbar.py` — 2026-12-25; see viewer controls pass in progress record.
- [x] `tools/viewer/shortcuts.py` — 2026-12-25; see viewer controls pass in progress record.
- [x] `tools/viewer/single_page.py` — 2026-12-25; see viewer host and single-page pass in progress record.
- [x] `tools/viewer/tab.py` — 2026-12-25; see imposition and document ownership pass in progress record.
- [x] `tools/viewer/tab_base.py` — 2026-12-25; see document pipeline pass in progress record.
- [x] `tools/viewer/text_editor.py` — 2026-12-25; see text editing, plugins and preflight pass in progress record.
- [x] `tools/viewer/viewport.py` — 2026-12-25; see viewer controls pass in progress record.

