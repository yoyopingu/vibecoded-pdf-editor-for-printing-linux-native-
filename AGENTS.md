# AGENTS.md — Folio

A desktop PDF viewer, page manager and prepress toolkit for print shops.
Python 3.9+ (PyQt6), shells out to Ghostscript, poppler, tesseract,
LibreOffice and CUPS. German is the source language; English is a translation
layer. License is GPL-3.0-only (PyQt6 requires it) — do not weaken it.

`README.md` has the full architecture and install notes. This file is the
short version plus the rules that keep an edit from undoing a previous fix.
Read the comment above the function you are about to change: the reasons are
written there, and a lot of them exist because the obvious version was wrong.

For ongoing codebase review work, read and update `docs/code-review-progress.md`.
It records which paths were examined, their limits, and the next areas to sweep.

## Commands

```bash
python3 main.py                # run from a checkout
python3 main.py datei.pdf      # one file; several files → sort/merge preview

python3 tests/run.py           # full suite, one process per module
python3 tests/run.py printing  # only modules whose name matches
python3 tests/run.py tools_crop::test_crop_preview_reuses_both_screen_render_caches
python3 tests/run.py --timings # per-test and per-module timings
pytest tests/test_render.py    # one module, if pytest is installed
```

Run from the repository root. Tests are headless (`QT_QPA_PLATFORM=offscreen`),
build their own PDFs, and import the source tree in place. After a change, run
the module you touched — not the whole suite, unless the change is
cross-cutting. `tests/test_hygiene.py` is the one to run when you move imports.
After verification, commit completed work before reporting it done. Keep any
unrelated changes out of that commit.

## Architecture

Imports only point downwards.

1. **`tools/render/`** — PDF → pixels. Depends on nothing above it.
   `document_cache` (pooled documents + the process-wide pdfium lock),
   `raster`, `region`, `images`, `caches`, `queue` (one worker; a page turn
   preempts thumbnails).
2. **`tools/viewer/`** — `model`, `canvas`, `single_page`, `page_grid`,
   `manage` (in-memory page-manager edits), `merge`, `tab`, `tab_base`,
   `panel`, `rulers`, `shortcuts`.
3. **`tools/printing/`** — `dialog` (what / on what / how), `preview` (draws
   the sheet), `handling` (poster, n-up, booklet PDFs; no Qt), `content`
   (Comments & Forms), `job` (a `PrintRequest` captured from the dialog, and
   the worker that carries it out; no widgets), `spool` (Ghostscript + `lp`,
   or Qt; no widgets — this is what gets tested when the shop is billed for
   the output), `prefs`.
4. **`tools/panels/`** — one module per sidebar tool, over `_shared.py`,
   `_verify.py`, `_colour.py`, `_cropmarks.py`, `_icc.py`, `_prepress.py`,
   `_imposition.py`.

**`tools/shell/`** — `style`, `settings`, `titlebar`, `window`, `instance`,
`inputs`, `crash_report`.

| Module | What it is |
| --- | --- |
| `tools/app.py` | Real entry point. Logging is installed before the panels import. Root `main.py` is only a dev launcher. |
| `tools/app_state.py` | Current document, page model, page, and the signals tools subscribe to. |
| `tools/_base.py` | `BasePanel`. `ensure_view_snapshot()` / `displayed_pdf()` flatten the page manager into a temp PDF. |
| `tools/jobs.py` | Background jobs other than PDF raster work. Owned, cancellable, waited for at shutdown. Raster tasks use `tools/render/queue.py`. |
| `tools/theme.py` | Live palette `_TV`. Mutated in place; do not rebind it. |
| `tools/i18n.py` | `tr()`. German source strings are the keys; English is `_EN`. |
| `tools/paper.py` | The one paper-size table. Hiding a size removes it from dropdowns but it still resolves. |
| `tools/colorspace.py` | Colour spaces of a page, one open per document, not per page. |

## Hard rules

### Internationalization
- Every user-facing string goes through `tr("Deutsch")`, and the English line
  goes in `_EN`. A string missing from `_EN` is shown in German in both
  languages.
- `QGroupBox` treats `&` as a mnemonic. A title that should show an ampersand
  is written with `&&` (`SEITENGRÖSSE & HANDHABUNG`).

### Concurrency
- Every pdfium call takes `PDFIUM_LOCK` in `tools/render/document_cache.py`.
  libpdfium is not thread-safe across documents either. Never hold that lock
  and the registry lock at the same time.
- Tool background work goes through `tools.jobs` (`run_async` on panels).
  PDF raster work goes through the existing single-worker `tools/render/queue.py`.
  Do not start a separate `threading.Thread` or `QThread` from a panel.
- Cancel owned jobs on tab close and window close (`cancel_owner()`).
- Widgets are touched on the GUI thread. A worker delivers results with a
  signal or the jobs callbacks. `QTimer.singleShot` created on a worker never
  fires — that thread has no event loop.
- A worker never drops the last reference to a Qt object it reports through.
  `tools/jobs.py` and the render queue return theirs with
  `tools.gui_release.give_back()`. Destroyed on the worker, the object dies
  while the GUI thread is delivering its last signal, and the process with it.
- Before touching a dialog a worker might outlive, check `_is_gone`
  (`sip.isdeleted`). `deleteLater` leaves a Python wrapper whose C++ half is
  already dead; using it does not raise, it takes the process down.

### What a tool is allowed to read
- Operations use the page-manager view (`ensure_view_snapshot()` /
  `displayed_pdf()`), not the file on disk. Reorder, rotate and insert live
  in `PageModel` until save. A screen preview may resolve each displayed
  position through `PageModel.page_source()` and `get_rotation()` instead of
  flattening the PDF; Crop/Scale does this to reuse the viewer's render cache.
  Never read the original path alone and lose unsaved page-manager edits.
- Do not guess a paper size. Unknown or "leave it to the printer" is `None` /
  empty, and the job sends no `media` option. Guessing A4 is how an SRA3 job
  printed an A4 area. Poster, N-Up and booklet are the exception that needs a
  real sheet: they refuse to print until the operator selects a resolvable
  stock from the paper dropdown. Queue-only sizes keep
  their measured dimensions as a `Custom.…` key; source-sized fallback is never
  allowed for imposed output.
- A page copied in the page manager is a second entry for the *same* source
  page. pypdf's `rotate()` adds to the `/Rotate` it finds, and a reader hands
  out the same page object for both entries, so the turn must go onto the
  writer's copy — `tools.pagebox.add_turned_page()`, which clones the page
  first. Turning the reader's page turned the second copy once more than the
  first, and the document's second page came out 90 degrees further round.

### Writing the page manager's view
- The pages of the view are written in one place: `tools.pagebox.write_view_pages(writer, sources, rotations)`.
  A module that resolves a turn (`get_rotation()`) must not put pages into a
  pypdf writer itself. `tests/test_pagebox_rules.py` enforces that.
- Write the view with `append`, not `add_page`. `add_page` copies the page
  but not the catalog's `/AcroForm`, so every field was gone from the
  flattened view and from the saved file as soon as the page manager had been
  edited: the Formulare tool reported no fields and Ctrl+S wrote a file that
  could no longer be filled in. `write_view_pages` appends the pages of one
  file in a single call — one call per page would copy the reader's
  resources once per page and double the file's size.
- The print path is the one exception: `tools/printing/spool.py` writes its
  subset itself, because it rebuilds the form for the printer
  (`tools/printing/content.py`) instead of keeping the catalog's `/AcroForm`.
- A quarter turn is told apart from a half turn in one place:
  `tools.pagebox.is_quarter_turned()`. A turn of 90 or 270 degrees swaps the
  page's width and height, a turn of 180 degrees does not. The places that
  still spell `rotation % 180` out are listed in
  `tests/test_pagebox_rules.py`; that list may only get shorter.

### Document input
- `tools/input_formats.py` owns accepted extensions: real Pillow readers,
  installed LibreOffice import filters whose document service can export PDF,
  and Ghostscript PostScript/EPS/Illustrator input. Keep every picker, drop
  target and conversion path on these shared sets. Header-only image plugins,
  media/archive placeholders and export-only formats are not PDF inputs.
- `tools/multi_open.py` is the shared converter for single and batch opens.
  Each input needs a unique output directory and isolated LibreOffice profile.
  Check the exact expected output and subprocess status; never pick the first
  unrelated PDF or accept stale output after a failed conversion.
- Preserve JPEG's main-image-only handling (including JPEG aliases); TIFF/GIF
  frames remain pages. Keep native image embedding when supported; decode only
  for unsupported alpha/colour modes or numeric sample display mapping.

### Document export
- `tools/export.py` owns the Save As format catalog and converters. Keep Ctrl+S
  as PDF save; Ctrl+Shift+S offers other formats. Non-PDF output is a copy and
  must not retarget the PDF tab or clear its model edits. Capture source pages,
  order and rotations on the GUI thread, then convert in a cancellable job
  owned by the tab. Honour partial selection only in the visible page manager.
- The Export File tool uses the same catalog and tab-owned export job.
  Its PDF option writes a copy, preserving both MediaBox and CropBox.
- Office export must explicitly choose Writer/Impress/Draw's PDF input filter
  and use an isolated LibreOffice profile (RTF uses flowing HTML instead).
  EPUB uses Cairo SVG pages in an EPUB 3 fixed-layout package; Writer's EPUB
  exporter cannot handle PDF-imported drawing objects. Never infer PDF export
  support from the list of Office files the app can open. Missing binaries get
  a named error.
- Resolve a page through `PageModel.page_source()`, never `foreign_src` or `src`
  alone: a file another tab has saved over is read from a private copy.
- Register a document made for a tab with `temp_ownership.delete_at_exit()`.
  Ctrl+S then asks for a destination instead of saving into it.
- A file staged with `mkstemp` is published with `tools.publish.publish_staged`,
  never a bare `os.replace`: the staging mode is 0600, and a document saved
  that way locks colleagues out of the shared folder.
- Stage all outputs before publishing, preserve existing files on failure, and
  confirm replacement of numbered page files. Multipage TIFF is a single file;
  SVG/EPS and other images use one numbered file per page.

### Memory
- Render caches are bounded by bytes, not by count, and entries carry a file
  revision (`_stat_key`). Keep both.
- The large full-page cache and small thumbnail cache are shared by screen
  previews. `cached_screen_page()` can use either. Keep the print preview's
  render path separate: its form and annotation visibility differs from the
  screen view, so shared screen pixels could misrepresent the printed sheet.

### Comments and tests
- Comments explain why, not what. When the behaviour changes, update the
  comment. Do not delete a rationale you have not replaced.
- Do not weaken a test to make it pass.
- `tests/test_hygiene.py` fails the tree for an unused import, a name read
  from module scope but never bound, a function-level import that repeats the
  module's own import, and an import cycle — including imports inside
  functions. `__init__.py` re-exports are exempt. A name that exists only to
  force an import order carries `# noqa` and a comment (see `tests/support.py`
  importing `tools.app`: loading `QtNetwork` later, once render threads exist,
  segfaults).

### External binaries
Missing `gs`, `pdftoppm`, `tesseract`, `soffice`, `lp` / `lpstat` (optional
`ocrmypdf`) must produce a message that names the missing program, not a
traceback. Dependency lists live in `requirements.txt` and `README.md` only.

### UI
- The page manager's options column lives inside its document tab. Keep the tabs
  attached when changing views. The grid materializes only viewport cards
  and shares one action strip among them. Rotate and drag edits use the
  manager's undo history. Inserted blank pages use a one-page source so
  adding a blank does not rebuild the document or invalidate existing rasters.
  Orientation selection reads displayed page geometry in an owned job.
- The tool list (`TOOLS` in `tools/shell/window.py`) is flat rows parted by
  grey lines, without group headings. Tool columns do not repeat the file name;
  the status bar shows it. An open tool hides the list and takes its place; the back
  arrow in its fixed header returns. Layout comes from the toolbar and has no
  arrow. PDF/X is a format of the export tool, not a tool of its own
  (`PdfxOptions` in `tools/panels/pdfx.py`).
- A tool that is only a form is a slim options column beside the single-page
  viewer (`BasePanel._setup`). It does not get its own preview pane.
  Crop/Scale (including N-Up) and Broschüre show their output sheets, and
  Graustufen keeps its own grid. `BasePanel.setup_split_view` supplies the
  common options column and preview frame for those three. The toolbar and
  document tabs span the window above the sidebar and workspace. The toolbar
  switches between Preview, Manage Pages and Layout. Crop/Scale and its
  output-sheet rulers live in Layout. A tool switch swaps
  the workspace below them without moving the document tabs or their pages.
  The tab strip shows a pointer preview and insertion marker for page and
  file card drops. Commit the new tab at the advertised slot, and only remove
  pages from the source once the destination PDF tab has opened.
  Holding Ctrl at drop time copies pages and leaves the source model intact.
- New widgets use `_TV` / `apply_theme_globally`. Check light and dark.
- Language selection saves the next launch's preference and shows an information
  dialog. Keep the current session and its translation language intact; never
  restart or close the app when a language is selected.
- Enter and keypad Enter run the visible tool's primary action, including
  when its shared page preview has focus. `BasePanel` owns these window
  shortcuts; hidden tools and modal dialogs must not trigger them. Respect
  the Run button's disabled state and disable shortcut auto-repeat. The
  ordinary viewer retains Enter page navigation when no tool is active.
  Enter commits an edited spin box value before running; otherwise a typed
  sheet size launched with the previous value still in the field.
- Thumbnail-grid shortcuts live in `tools/viewer/shortcuts.py`; global zoom
  routing is in `tools/viewer/panel.py`. `MainWindow._switch()` sets the active
  tool preview, so Ctrl+0 / Ctrl+1 act on the visible Crop/Scale sheet
  instead of the hidden viewer. `PreviewPane` in `tools/panels/_shared.py`
  owns fit and physical-size zoom for those sheets. Do not add a conflict.
- Those sheets zoom like the page view: the anchor, scroll, limits and screen
  DPI rules live once, in `tools/viewer/viewport.py`. A sheet renderer asks
  `PreviewPane.begin_sheet()` which part to allocate (past `MAX_RENDER_PX`
  only the visible window) and places source pages with `draw_page()`, which
  re-renders the visible part at the exact size when the cached image is too
  coarse. Do not allocate a whole zoomed sheet or cap its pages at the cache's
  resolution.
- Both views have one vertical track for the whole document
  (`viewport.sync_document_track`); do not add a second bar for panning. The
  panels' `PreviewPageBar` only holds the page index and stays hidden.
- Guides are shared too (`GuideHost` / `GuideSurface` in `rulers.py`). In both
  views a cyan guide belongs to its page (or N-Up sheet) and an orange one,
  pulled out with Shift held, to the document. Only orange ones are measured
  (`tools/viewer/dimensions.py`). Guide changes are undo steps (the page view
  shares its page-edit stack, Layout has one per document). The toolbar arrows
  call `PageViewerPanel.history()`, which must match what Ctrl+Z does in the
  view on screen. They are hidden until usable, so anything that changes a
  history or swaps the view emits `AppState.history_changed`.
- Scale/Crop has no mouse drawing and no crop undo stack. Its first section
  is the outer base sheet and is labelled **Blattgröße / Sheet size** (the PDF
  MediaBox): it holds the standard/custom size, synced percentage/readout and
  signed Ränder (+ cuts, − extends the paper); editing Ränder drops the
  format preset. The second section is labelled **BleedBox** and carries the
  former CropBox controls: "Unverändert" (default, no scaling), "Wie
  Blattgröße" (use the sheet as the BleedBox area) and the fixed/custom size
  selector, plus content scaling modes (proportional fit, scale-and-crop,
  scale-and-stretch) applied when a target is active. It is centred inside
  the sheet and can never exceed it. Width/height fields show the chosen
  BleedBox dimensions, stay in sync with the fixed/custom format selector, and
  scale content into the resulting box. Editing either field selects the custom
  format; an edit started from Unverändert keeps the source BleedBox as its
  resize reference. The absolute override rides on `PressBoxes.bleed_size`,
  so preview, N-Up preparation and the written box share one geometry. The
  preview paints the BleedBox outline by default; a TrimBox equal to it is
  not painted over it in green. It writes `/BleedBox`; the output page's
  MediaBox and CropBox stay at the chosen sheet size (never shrink CropBox to
  the BleedBox, or the resulting page looks wrong in viewers). The old
  separate BleedBox artwork/inset section is gone; TrimBox sits inside the
  new BleedBox. Write TrimBox even when it coincides with the BleedBox, since
  the PDF default for TrimBox is CropBox. Default trim is 3 mm inside BleedBox
  on every edge; applying just that default preserves the source coordinates
  and editable forms. Actual layout edits, including sheet-only changes, bake
  printable appearances on the processed pages before moving the artwork.
  Preview and export share box, placement and cut-mark geometry. Corner ticks
  align with TrimBox and begin outside BleedBox;
  `PressBoxes.layout(..., outer_sheet=...)` lets them use the slug between
  BleedBox and the outer MediaBox sheet. Preflight measures declared bleed
  from BleedBox, excluding the slug used for marks. Mark activation is separate
  from the pattern dropdown in TrimBox. The paired cutting guides and the
  continuous hand-cut outline sit in the waste strip, which may include bleed.
  With BleedBox set to Unchanged, use the source's declared bleed or visible
  page fallback. Added stock stays outside the bleed so it makes room for marks.
  Document box overlays are screen-only. TrimBox has always-visible width/height
  fields synchronized with its format selector. The default mode derives those
  fields from the 3 mm inset geometry; editing either field selects Custom and
  centres the absolute size inside BleedBox. There are no per-edge TrimBox
  editors and no add-bleed-to-finished-size option.
- The viewer's rough-crop tool is the icon in `DocumentNavigation` (hidden in
  shared `PreviewPane`s). `PdfPageCanvas` turns the drag into fractions of the
  displayed page; `SinglePageView` asks whether to apply the crop to the
  current page or all pages, writes a one-page temp PDF with the cut CropBox
  via `pagebox.crop_page_file` and points `model.foreign_src` at it, so
  rendering, saving and printing all see the cut page. Each application is one
  `QUndoCommand` on the viewer's stack, reversible with Ctrl+Z/Ctrl+Y. Escape
  cancels the active crop before the global viewer key filter returns to
  single view.
- Paper sizes come from `tools/paper.py`. No local size table.
- N-Up is an optional second stage of Scale/Crop with its own paper format,
  margins, gutters, placement and 100% option. Its header toggles the stage
  directly and stays independent of the three page preparation headers.
  The three page preparation
  sections always describe a single input piece, and N-Up can bypass them.
  Compose preparation and placement geometry for vector export and the
  Sheet preview. Page and Sheet share the navigation controls. Read metadata
  in an owned job and reuse the visible PageModel sources and screen caches.
- N-Up piece marks align with placed trim. Both N-Up mark options use
  the TrimBox pattern, independently of its activation checkbox.
  The full visible page is the fallback if the source declares no boxes.
  The whole-sheet option marks the grid's perimeter in the stock margins.
  Blank slots have no piece marks. Corner ticks shorten in narrow gutters.
  Marks stay clear of neighbouring artwork and remain inside the physical sheet.
- N-Up's single-sided cut-and-stack source mode puts consecutive page runs
  into slot piles in reading order (left to right, then top to bottom).
  Double-sided mode emits front/back sheet sides, pairs consecutive source
  pages on each physical piece, and mirrors back-side slots within each row
  for long-edge duplex on portrait stock. Preview and export share
  `_nup_sheet_pages`, including the grid column count; retain blank padding so
  uneven jobs stack in order. A one-page job places that page only once in
  sequential and cut-and-stack modes, leaving unused slots blank (with a blank
  back in double-sided mode); repeat mode intentionally fills every slot.
- The booklet sidebar preview walks `_booklet_sides` front/back faces, including
  padding, using `PreviewPane` for navigation and zoom. Resolve PageModel
  sources directly and reuse the shared screen caches; never flatten or
  rasterise an imposed PDF for this screen preview. Read page-tree dimensions
  in an owned job so complex page content cannot delay placeholder geometry.
- Stylesheet traps that have already shipped as bugs:
  - A `QCheckBox` / `QRadioButton` without `background: transparent` paints
    an opaque bar across the group box.
  - Indicator `border` is drawn *outside* `width` / `height`, and the row
    does not grow to fit it. A ticked control is then clipped top and bottom.
    Draw the mark inside the box, and give the control a `min-height` that
    holds it.
  - `QSpinBox` up/down buttons: any paint property (even a transparent
    background) replaces the native arrows with empty slivers. Width only.
  - `QComboBox` gets its height from `min-height`, never from vertical
    padding — padding makes the popup one row short. Do not restyle
    `::drop-down` or the arrow disappears.
  - An unscoped `QWidget { background }` paints every plain widget, including
    panes inside a group box. A transparent override has to name the object
    (`QWidget#printPaneHost { background: transparent }`). A stylesheet with
    no selector does not do that job.
  - Set `selection-color` together with `selection-background-color` on input
    fields. The native white selected text is unreadable on the light theme's
    pale selection background, including inside numeric editors.
  - The app stylesheet sets `QSpinBox` to 36 px. The print dialog overrides
    that to 30 px so the percent box does not span two radio rows.

## Print dialog

- The print progress popup tracks preparation and handoff. Page events carry
  document page numbers (or output sheet numbers for imposed layouts).
  Ghostscript and pdfium can leave the page bar busy while they work because
  they do not supply a within-page percentage. Queue acceptance completes
  the popup; it cannot report physical printer progress. Cancellation and
  handoff are atomic: cancel before handoff prevents `lp` and destination
  publication; after handoff the UI refuses to claim cancellation. An
  unconfirmed `lp` handoff never retries automatically through Qt.

`docs/print-dialog-concept.html` is the original arrangement (preview left,
settings right, text tabs for Größe / Poster / Mehrere / Broschüre, no Page
Setup, no odd/even subset, copy order as `1,2,3,1,2,3` vs `1,1,2,2,3,3`).
The live dialog has moved on purpose. Do not revert these to match the HTML:

- No hover tips. Nothing in `tools/printing/dialog.py` calls `setToolTip`.
- No Farbraum dropdown. Kommentare & Formulare sits in the sheet-options
  footer. Graustufen on a real printer is a CUPS option; the spooled file
  keeps its colour so the job can be re-routed. Print to PDF is the
  exception: gray is baked into the file, because the file is the output.
- **Feste Größe** percent is not in `prefs.REMEMBERED`. `PrintDialog.done`
  sets it back to 100. Do not restore it from saved settings.
- **In PDF drucken** (`PDF_PRINTER` in `dialog.py`) is not a queue. It is
  always in the printer list. Drucken asks for a path; `build_print_pdf`
  writes the vector job and `write_raster_pdf` writes it when Als Bitmap is
  on. Copies, duplex and the tray are disabled for that target. Fit, Shrink
  and the percentage are applied in the file. Automatic chooses sheet axes
  for each displayed page. Imposed Poster compares both stock orientations
  per source page and keeps the one needing fewer tiles (portrait on a tie),
  in PDF and physical jobs alike; imposed N-Up uses one canonical portrait
  geometry for the whole job. Page reversal never chooses the stock geometry.
- `handling.size_orientation` shares Size-mode geometry across preview,
  vector output and Qt raster output. Preserve CropBox and model rotation.
  Physical Automatic turns content to fit portrait stock axes. Automatic
  Fit/Shrink on the vector path can still use the driver's imageable area.
  For explicit orientation on known stock, lay out the entire sheet in the
  app and rotate the landscape layout into portrait feed coordinates.
  Some filters turn mismatched page shapes during Fit even with auto-rotation
  disabled. Send these prepared sheets at 100%, with no further rotation.
  Prepared pages and named media share feed axes. Leave CUPS
  `orientation-requested` unset because a queue can apply it as another
  rotation (observed on the C70). Keep `pdfAutoRotate=false` and
  `landscape=false`.
  Apply all fixed percentages before Ghostscript so it cannot clip first.
  Unknown paper keeps displayed page axes and sends no guessed media or
  orientation to CUPS. Fit and Shrink still apply there: CUPS does them, or
  the Qt path once the device's own sheet is known. The Qt fallback leaves the device's paper size alone
  and sets the first page orientation before `QPainter.begin`.
- Custom stock dimensions may be entered landscape-first. Normalize their
  axes before applying Automatic/Portrait/Landscape in vector and Qt paths.
  Bitmap Print to PDF uses the selected sheet dimensions and centres the
  existing raster on that PDF page; the raster's own size is not the paper.
- The window must fit the screen **including the title bar**. A frame inset
  of 0 means the window manager has not answered yet, not that there is no
  title bar. `_fit_on_screen` reserves one and runs a second pass.
- The action bar is outside the scroll area and tall enough for the button's
  `sizeHint` plus its margins. A shorter bar lets Drucken paint past the
  window.
- `QScrollArea` with `widgetResizable` shrinks its child to the viewport
  whenever the viewport is taller than the child's *minimum*. The last row
  is then clipped and no scrollbar appears. `_content_height` raises the
  settings pane's minimum to its size hint so a short screen scrolls instead.
- Preview width steps down on a narrow window (316 / 260 / 210). Combos use
  `AdjustToMinimumContentsLengthWithIcon` so the longest printer name does
  not force the dialog off the screen. The page-range field may shrink; it
  is not fixed at 148 px.
- The preview is a composite pixmap. Do not rasterize the imposed poster /
  n-up / booklet PDF inside the preview worker. That double render, in the
  same process as the printing tests, trips the heap fault. The spooler
  prints the real PDF from `handling.py`.
- `handling.preview_sheets` shares output geometry and page order with the
  preview. Render each visible source separately, preserving aspect ratio;
  never repeat the first page in every slot. Print-preview rasters are kept
  only for the visible sheet (at most 16 sources). Booklet navigation walks
  front and back faces, including padding and the selected sheet range.
- Apply Comments & Forms before imposition, then pass `DOCUMENT` downstream.
  Applying "form fields only" again to an imposed sheet erases its content.
- Bake selected stamp and markup appearances into the temporary job before
  any layout transform. Annotations left in /Annots keep their old coordinates
  and can be dropped by the queue. Report a preparation error if a selected
  mark cannot be baked, before any file is published or job is spooled.
- Booklet always fits pages into their half-sheet. Its automatic-rotation
  checkbox controls a quarter turn, not whether fitting is enabled.
- Booklet reuses `tools/panels/impose.py` (`_booklet_sides`, `_build_impose`).
  Do not reimplement saddle-stitch. Do not silently tick duplex.
- N-up reuses `_build_nup`. `border` defaults to false so the sidebar tool
  does not grow hairlines the operator did not ask for; the dialog passes
  its own checkbox.
- Multiple's Auto-rotate compares the standard and transposed grids on
  the chosen stock and uses one grid for the job. Turn each source page
  when this improves its fit in the chosen slot. Preview and output share
  the grid and the preview reports the result for the visible sheet.
- Poster preview navigation follows source pages. Draw each full page with
  its sheet grid and overlap, and report the current page's sheet count.
  Center artwork in the assembled sheets in both the preview and output,
  measuring the full extent with overlap before calculating the inset.
- Poster tile counts must cover the full scaled source image. The first tile
  covers a full sheet; later tiles add sheet minus overlap, so overlap can
  add rows/columns (200% A4 on A4 is 2×2 without overlap, 3×3 with a small
  overlap). Preview and output share `poster_grid` / `poster_steps`. Apply
  `FIT_EPS_PT` in points, not to a dimensionless ratio that could hide real
  edge content. Cut marks point inward; the shared crop-mark helper draws
  outward and falls off the sheet.
- Imposed jobs are spooled at scale index fixed and 100 %, because the page
  is already the sheet. Physical Poster is the exception: each tile is fitted
  once to the printer's printable area so edge content is not clipped. Print
  to PDF has no hardware margin and stays fixed. Booklet forces the
  orientation the sheet actually has.
- The spool's Ghostscript rewrite emits PDF 1.7 (`_GS_COMPAT` in `spool.py`).
  The Xerox queues pass the file through RAW and the printer's own reader draws
  it; that reader blanks the 1.5 rewrite of a document while 1.7 and the source
  print in full. Do not lower it without testing on the press.
- Collate is the `collate` property (bool), not a checkbox. `orient_idx` is
  0 auto, 1 portrait, 2 landscape.
- An explicit printer switch reloads CUPS defaults for the selected queue.
  Leave paper, tray and colour on printer-default entries. Duplex resets
  with them: the job in flight belongs to the printer being left, so the
  target starts from the queue's duplex setting — one-sided when the queue
  reports none. IPP `sides-default` outranks the starred driver option from
  `lpoptions -l`; conflicting IPP defaults resolve to one-sided. Show a
  loading message in place of the duplex controls while
  the switch waits for CUPS, so a provisional one-sided value cannot look like
  the effective setting. The remembered job is restored by an *open*, not by a
  switch. There, and for the job being spooled, what the operator last used
  on that printer (remembered, or stored the moment the box is touched)
  outranks the reported duplex setting. The initial dialog open still
  restores the last successful job and otherwise starts one-sided.
- Enter prints (`_make_enter_print`). The preview's page arrows are
  `QPushButton`s and would otherwise become the dialog's default button.
  A focused Abbrechen still cancels.
- Tests reach into the dialog by attribute name (`scale_fit`, `printer_combo`,
  `paper_combo`, `handling`, …). Grep `tests/` before renaming one.
- Form fields: `prepare_print_pdf` in `content.py`. Ghostscript ignores
  `/NeedAppearances`, and a naive page subset drops `/AcroForm`. Both used
  to print empty boxes.

**N-Up Layout** lives in **Zuschneiden / Skalieren**, and **Broschüre /
Ausschießen** has its own sidebar entry. The dialog's imposition is print-time
only.

## Tests, the heap fault

A full suite in one process dies of a heap fault about three times in eight,
late, after most tests have passed. `python3 tests/run.py` with no arguments
is one process per module for that reason. `--one-process` reproduces it on
purpose. The runner calls `os._exit` so Qt/pdfium teardown cannot turn a
green run into a non-zero status.

Printing tests were split into behavior modules because piling `PrintDialog`s,
tab switches and pdfium renders into one process can fault. The isolated
`test_printing_dialog` module can still crash intermittently, including after
some PASS lines and before its summary. Rules:

- Close every dialog you open, in `finally`, and `deleteLater` the tab.
- Do not add a test that opens a dialog just to look at it. Assertion-only
  checks on `spool.py` / `handling.py` belong there or in
  `tests/test_print_handling.py`, not in another `PrintDialog`.
- Run `python3 tests/run.py printing` on its own. If a module crashes, report
  it separately from assertion failures and rerun that module to see whether
  it repeats. PASS lines before a crash do not make the run green. Investigate
  a repeatable crash or FAIL rather than attributing it to the old heap fault.
- `tests/support.py` sets `FOLIO_LOG_DIR` to a temp dir before importing
  the app. Do not point test logs at the user's real log.

## Project layout

```
main.py                  dev launcher (not installed)
tools/app.py             real entry point
tools/render/            pdfium, caches, render queue
tools/viewer/            canvas, tabs, page manager, merge, rulers
tools/printing/          print dialog, preview, spooling
tools/panels/            sidebar tools + shared helpers
tools/shell/             window, style, settings, single-instance
plugins/                 dropped-in BasePanel subclasses
tests/                   tests/run.py is the pytest-free runner
docs/                    print-dialog concept, i18n notes
```
