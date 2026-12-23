# CopyShop PDF Suite

A desktop PDF viewer, page manager and prepress toolkit built for copy shops —
the jobs you do before something goes on paper: reorder and rotate pages, merge
files, impose a booklet, check a document is printable, and send it to a
printer.

Written in Python with PyQt6. The interface ships in German and English
(Einstellungen ▸ Sprache).

![CopyShop PDF Suite](docs/screenshot.png)

> **Screenshot placeholder** — drop a PNG at `docs/screenshot.png` and this
> renders. Nothing else depends on it.

---

## What it does

**Viewer and page manager**

- Tabbed viewer with continuous zoom, page navigation and text selection.
- *Seiten verwalten* — a thumbnail grid for the whole document: reorder by drag
  and drop, rotate, delete, duplicate, cut/copy/paste, insert blank pages,
  insert pages from other files, undo/redo. Edits live in memory until you
  save, and every tool sees the document as the manager shows it.
- Opening several files at once goes straight to a sort preview, where they can
  be merged into one document or opened as separate tabs. Images and Office
  documents, vector drawings and PostScript files are converted on the way in.
- Printing with page ranges, copies and collation, paper size and tray,
  orientation, scaling, duplex and a colour mode. The dialog reopens with
  the last successful job's settings. Switching printers resets paper, tray,
  colour and duplex to that printer's system defaults. The duplex controls
  show a loading message until the queue responds. The IPP duplex default
  takes precedence over the driver default; conflicting IPP values, or no
  reported duplex default, mean one-sided. Paper defaults to
  **Wie im Drucker eingestellt** ("as set on the printer"), which
  sends no size at all and lets the queue's own setting stand — the right answer whenever what you mean to print
  on is what is loaded, and the only one that works for oversized stock like
  SRA3 on a driverless press that reports no sizes to choose from. Name a size
  only to override that, or type one under **Benutzerdefiniert**. Picking a
  tray brings the size loaded in it along (read from the printer over IPP), so
  the job cannot ask for one size out of a tray holding another. The preview
  then shows the page alone — no sheet, no bleed marks — because none of that
  is known until a size is named. The spooled
  job is verified against what was requested.

**Tools** (left sidebar; an open tool takes the list's place, ← brings it back.
Crop/Scale is **Layout** in the toolbar.)

| Tool | What it does |
| --- | --- |
| Zuschneiden / Skalieren | set stock, bleed, finished size and cut marks, with optional N-Up |
| Broschüre / Ausschießen | booklet imposition with correct sheet order |
| Seitenzahlen | page numbers |
| OCR — Texterkennung | make scanned PDFs searchable |
| Formulare / Reduzieren | fill and flatten AcroForms |
| Druckvorstufenprüfung | preflight: bleed, fonts, image resolution, colour, layers |
| Farbprofil / CMYK | colour profile conversion |
| Graustufen | greyscale conversion that refuses to damage a page |
| Datei exportieren | save a copy as PDF, press-ready PDF/X-4 (or X-3), image, vector, Office, or text |
| Komprimieren | Ghostscript-based size reduction, output validated |
| Plugin-Manager | install your own tool panels |

---

## Requirements

**Python 3.9 or newer.**

### System binaries — pip cannot install these

The app shells out to several external programs. They are *not* Python packages
and will not appear in any `pip install`; without them the matching features
fail with a message telling you what is missing.

| Binary | Needed for | Required? |
| --- | --- | --- |
| `gs` (ghostscript) | Compress, Greyscale, Farbprofil/CMYK, print colour conversion, PostScript/EPS input; PDF/X-4 requires 10.07.1 or newer | yes, for those tools |
| poppler (`pdftoppm`, `pdftocairo`, `pdftotext`, `pdftohtml`) | OCR rendering; image, vector, text/web and EPUB export | yes, for those conversions |
| `tesseract` + language data | OCR | yes, for OCR |
| `soffice` (LibreOffice) | opening Office/text/vector files; saving Office documents, presentations and drawings | only for those formats |
| CUPS (`lp`, `lpstat`) | printing | only for printing |
| `ocrmypdf` | optional OCR back end — adds true deskew and PDF/A | optional |

Without `ocrmypdf`, OCR still produces searchable PDFs by driving `tesseract`
directly.

### Python packages

See [`requirements.txt`](requirements.txt). Derived from the actual imports:
<<<<<<< HEAD
PyQt6, pypdf, pikepdf, pypdfium2, PyMuPDF, Pillow, img2pdf, reportlab, pdf2image.
=======
PyQt6, pypdf, pikepdf, pypdfium2, Pillow>=11.3, img2pdf, reportlab, pdf2image.
Pillow 11.3+ provides PFM reading and QOI encoding.
>>>>>>> experimantal_task

---

## Install

### Arch / CachyOS

```bash
# system binaries
sudo pacman -S ghostscript poppler tesseract tesseract-data-deu tesseract-data-eng \
               cups libreoffice-still

# Python packages available in the official repos
sudo pacman -S python-pyqt6 python-pypdf python-pikepdf python-pillow \
               python-reportlab img2pdf

# for the remaining packages, use the venv route below
paru -S python-pypdfium2 python-pdf2image
```

### Debian / Ubuntu

```bash
# system binaries
sudo apt install ghostscript poppler-utils tesseract-ocr tesseract-ocr-deu \
                 tesseract-ocr-eng cups libreoffice

# Python packages
sudo apt install python3-pyqt6 python3-pypdf python3-pikepdf python3-pil \
                 python3-reportlab python3-img2pdf
pip install pypdfium2 pdf2image 'PyMuPDF>=1.24.12,<2'
```

### Any distro — virtualenv

The reliable route. Install the system binaries with your package manager
first, then:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# optional OCR back end
pip install ocrmypdf
```

### As a package

```bash
pip install .            # provides a `copyshop-pdf` command
pip install '.[ocr]'     # …with the optional OCR back end
```

---

## Running

```bash
python3 main.py                    # empty
python3 main.py datei.pdf          # one file
python3 main.py *.pdf              # several — opens the sort/merge preview
```

Non-PDF arguments (images, Office documents, vector drawings and PostScript) are converted on open.

The app is single-instance: launching it again while a window is open hands the
files to that window instead of starting a second copy.

`install.sh` / `uninstall.sh` install a desktop entry and launcher for a
system-wide setup; they are optional and not needed to run from the repo.

### When something goes wrong

The app says so. An unexpected error raises a dialog with a plain-language
cause where it recognises one — an encrypted file, a missing Ghostscript, a
full disk — the full traceback behind **Show Details**, and a button to copy
the report. Unrecognised failures say they are unrecognised rather than
guessing, and the same fault repeating shows one dialog, not one per repaint.

A native crash cannot announce itself as it happens: a segfault leaves no
interpreter to build a dialog with. It is reported at the next start instead,
once, and cleared after.

**Help → Fehlerprotokoll anzeigen** ("Show error log") opens the folder holding
both log files. Started from the desktop entry the app has no terminal, so
these are the only record:

| File | What it holds |
|---|---|
| `copyshop.log` | Everything Python-level: errors, warnings, Qt's own diagnostics, and an unhandled exception from any thread. Rotates at 2 MB, three kept. |
| `copyshop-crash.log` | Native crashes — a segfault takes the interpreter out with no exception to report, so this is written by `faulthandler` from the signal handler itself. |

Both live in `${XDG_DATA_HOME:-~/.local/share}/copyshop_pdf_suite/`. Set
`COPYSHOP_LOG_DIR` to put them somewhere else.

A session that logged `starting` and never logged `exiting cleanly` is one that
died rather than quit — check `copyshop-crash.log` for the same timestamp.

---

## Tests

Regression suite — no fixtures on disk. It generates its own PDFs in a temp
directory, runs headless, and exits non-zero on failure.

```bash
python3 tests/run.py               # everything, no pytest needed
python3 tests/run.py zoom render   # only modules whose name matches
pytest tests/test_render.py        # if you have pytest
```

Both runners see the same 112 tests. `tests/run.py` exists because the
interpreter this app runs on has PyQt6, pypdfium2, pikepdf and reportlab but
not necessarily pytest, and a suite the app's own machine cannot run is not
much of a suite.

One caveat, stated plainly. A full run in a *single* process dies of a heap
fault about three times in eight — deep in, long after most tests have reported
PASS. Every test passes; a crashed run is one that got most of the way and fell
over. Both runners are affected, so it is the app or its libraries in a process
that has built and destroyed the whole GUI a hundred times over, not the
runner.

A single module has never been seen to crash, under either runner. So
`python3 tests/run.py` with no arguments runs **one process per module**:
8 clean runs out of 8, against 5 out of 8 for the same tests in one process.
`--one-process` keeps the old behaviour, because the next person to look at
this needs the reproduction.

That is a way around the fault, not a fix. Chasing it properly means ASAN or
valgrind against Qt and pdfium, which has not been done.

The tests are grouped by subject — `test_viewer_zoom.py`, `test_printing.py`,
`test_render.py` and so on — over `tests/support.py`, which holds the
QApplication, the fixture PDFs and the helpers more than one subject uses.

It tests the source tree in place, so run it from the repository root. Tests
that need an external binary (OCR) skip themselves and say so when it is
missing.

---

## Architecture

Four layers, and imports only ever point downwards.

**`tools/render/` — turning a PDF into pixels.** Depends on nothing above it.

| Module | Responsibility |
| --- | --- |
| `document_cache.py` | Open documents and their parsed pages, both pooled. Loading a page of a large PDF costs hundreds of milliseconds and hundreds of megabytes, so neither is done twice. Also owns the process-wide pdfium lock: libpdfium is not thread-safe even across different documents. |
| `raster.py` | One page, one bitmap, through pdfium's progressive API — so a render that is no longer wanted stops in milliseconds instead of finishing. |
| `region.py` | What to render for a viewport, and the whole-pixel geometry both sides agree on. Past a certain zoom the viewer renders only the window on screen. |
| `images.py` | Whole-page renders, and the arithmetic of what scale to render at. |
| `caches.py` | The thumbnail and full-page LRUs, evicted by what the user is looking at rather than by age. |
| `queue.py` | One worker, a priority heap, and the render tasks. A page turn preempts the thumbnail in flight. |

**`tools/viewer/` — showing it.** One module per part: `model`, `canvas`,
`single_page`, `page_grid`, `manage`, `merge`, `tab`, `panel`.

**`tools/printing/` — putting it on paper.** `dialog` decides what to print, on
what, and how; `preview` draws the sheet as the printer will produce it; `spool`
is the sending — Ghostscript and lp, or Qt. `spool` takes a path, a page model
and the settings, and touches no widget, which is what lets it be tested
directly: it is the part that has to be right when the shop is billing for the
output.

**`tools/panels/` — the tools.** One module per sidebar entry —
booklet, compress, crop/scale, page numbers, export, greyscale, forms,
OCR, preflight, PDF/X (a format of export), colour profile — over shared helpers in `_shared.py`,
`_verify.py`, `_colour.py`, `_cropmarks.py`, `_icc.py`, `_prepress.py` and
`_imposition.py`.

**`tools/shell/` — everything around the documents.** `style` (palette,
stylesheets, window icon), `settings` (persisted preferences and their
dialogs), `titlebar`, `window` (`MainWindow` and the sidebar), `instance`
(a second launch hands its files to the running window), and `inputs` (click a
number field and its value is selected, ready to be typed over — one event
filter on the application rather than a subclass per field). `tools/app.py` is
the entry point; `main.py` at the root is a launcher for running from a
checkout, and is deliberately not installed.

And the rest of `tools/`:

| Module | Responsibility |
| --- | --- |
| `_base.py` | `BasePanel`, the contract every tool panel follows — current-file bar, log box, the run button, and `run_async()` for off-thread work. Also `displayed_pdf()`, which flattens the page manager's in-memory edits into a temp PDF so tools operate on what the user sees rather than what is on disk. |
| `jobs.py` | The one mechanism for background work: owned, cancellable, and waited for at shutdown. `Progress` is what a worker body is handed — a progress reporter that also carries the Stop flag and can run a subprocess that dies with it. |
| `app_state.py` | Small singleton holding the current document, page model and page, plus the signals other parts subscribe to (`pdf_changed`, `result_ready`, `status_message`). How a tool finds the open file without asking for one. |
| `input_formats.py` / `multi_open.py` | Input capabilities from Pillow and LibreOffice registries; shared file-dialog filters and PDF conversion through img2pdf, Ghostscript and LibreOffice. |
| `theme.py` | The live palette every widget paints with, and the switch between light and dark. Shared by the viewer, the panels, the print dialog and the window, so it belongs to none of them. |
| `colorspace.py` | Which colour spaces a page uses, read from the file's structure — declared spaces, image spaces, and the colour operators in the content streams, recursing into Form XObjects. Shared by the viewer's label, the Farbprofil tool and the greyscale scan, which each used to have their own copy and disagree. Read through one open of the file for the whole document, not one per page: opening a 500-page PDF costs 83 ms and reading every page out of it 181 ms, so asking page by page made a long document slow to browse precisely because it was long. |
| `i18n.py` | `tr()` and the German→English string table. German source strings are the keys. |
| `paper.py` | The paper sizes the application offers, in one place — built-ins plus whatever the shop adds in Einstellungen ▸ Druckvorstufe. Every size dropdown in the app is built from it: the tools, the print dialog and its fallback list. There were three separate tables before, and they had drifted: the tools reached A0 and had never heard of SRA3. Hiding a size takes it off the dropdowns without stopping it resolving, so a job saved with one keeps working. |
| `logging_setup.py` | The log files and everything that feeds them: rotation, the exception hooks for the main thread and every worker thread, Qt's own message handler, and `faulthandler` for native crashes. Installed from `app.py` before the panels are imported, so a failure while importing them is still recorded. Deliberately Qt-free — it hands failures to a registered reporter rather than drawing anything itself. |
| `shell/crash_report.py` | The other half: the dialog that shows a failure to the user, the plain-language guesses at its cause, and the report of a native crash the previous run died of. Marshals onto the GUI thread, since the thread that failed is rarely the one that may build a widget. |
| `plugin_manager.py` | Discovers `BasePanel` subclasses in `plugins/`, and the panel for installing them. |

Drop a `.py` file defining a `BasePanel` subclass with a `PLUGIN_NAME` into
`plugins/` and it appears in the sidebar on next start.

---

## License

GPL-3.0-only — see [LICENSE](LICENSE).

This is not a preference. The app links PyQt6, which Riverbank distributes under
the GPL v3, so a distributable combined work has to be GPL-compatible. If you
would rather allow later versions of the GPL, change the `license` field in
`pyproject.toml` to `GPL-3.0-or-later`; the licence text is the same either way.

### Print orientation

With a paper size selected, **Automatic** shows how each page turns onto
the physical stock. **Portrait** and **Landscape** keep the source content
upright in the chosen layout. The app prepares that layout before sending it
to the printer so the queue does not need to rotate or fit it again.
Automatic Fit and Shrink on the vector path still use the driver's actual
printable area. Fixed percentages are applied before sending the job.

When paper is left to the printer, the app preserves the displayed page
orientation and lets the printer handle the unknown stock. Choosing a paper
size makes automatic rotation independent of printer-side rotation filters.
Print to PDF continues to produce portrait or landscape sheets per source page.
Automatic Poster compares both stock orientations per source and chooses the
one needing fewer tiles (portrait on a tie), for PDF and physical jobs alike.
N-Up uses one canonical portrait geometry per job. Physical Poster tiles are
fitted once to the printable area; Print to PDF has no hardware margin.
Poster, N-Up and booklet require an explicitly resolvable paper size rather
than guessing from the source pages.

### Prepare a print sheet

**Crop / Scale** previews the result as you set up the sheet. The colours on
the three section headers match the outlines on the preview. Only selected
cut marks print. The coloured guides stay on screen.

1. In **Paper size / Sheet size**, choose the stock or enter custom
   millimetres, or type a percentage to scale the sheet relative to the source
   page. The percentage readout follows mm and stock changes. The **Ränder**
   fields cut the sheet from the source page (+ crops, − extends the paper).
   This is the base size everything else is placed on.
2. In **BleedBox**, **Unchanged** (the default) uses the original BleedBox, or
   the original visible page if no BleedBox is declared. Added sheet space
   stays outside that box. **Same as sheet size** uses the whole sheet, and
   a fixed or custom size centres a smaller BleedBox inside the sheet. The
   **Breite** and **Höhe** fields show the current BleedBox dimensions and
   stay in sync with the selected fixed or custom size. Editing either field
   selects **Custom**. If the edit starts from **Unchanged**, the resized box
   stays centred on the source BleedBox. Content scales into the resized box.
   The preview shows the BleedBox outline by
   default; a TrimBox that coincides with it keeps the BleedBox colour.
   **Scale content** decides how the page fills that area: **Scale
   proportionally** leaves white bands where proportions differ, **Scale and
   crop** fills every edge and cuts the overflow, and **Scale and stretch**
   distorts to fit exactly. **Unchanged** keeps the original artwork scale
   until you edit the BleedBox dimensions. The output
   page's MediaBox and CropBox remain the sheet size; the BleedBox is stored
   as the PDF BleedBox inside that sheet.
3. In **Finished size**, the TrimBox starts 3 mm inside the BleedBox on every
   side by default. The **Breite** and **Höhe** fields show its current dimensions
   and stay in sync with the format selector. Editing either field selects
   **Custom**; fixed and custom sizes are centred inside the BleedBox and cannot
   exceed it. The default mode continues to apply 3 mm independently to each
   page. For A4 with 3 mm bleed, set the BleedBox to 216 × 303 mm and
   choose A4 as the finished size. Turn on **Add crop marks** and choose a
   **Crop mark pattern**. **Corner marks with 1 mm cutting guides** add two
   guides per edge that survive the perpendicular cuts. **Corner marks with
   registration crosses** add targets outside the bleed for comparing
   front-to-back alignment. **Cut outline for ruler and knife** draws four
   continuous waste-side lines. Cut along the inside edge of each line.

With the default settings, exporting a copy keeps the original page boxes and
editable forms. When you change the layout, printable form values and stamps
on the processed pages become part of the artwork so they follow the same
crop and scale.

### Arrange multiple pages on one sheet

Open **N-Up Layout** inside **Crop / Scale** to turn it on. Click its header
again to turn it off. Choose standard stock, a custom output size, or automatic sizing from
the current source page, grid, margins and gutters. N-Up also controls source
order and placement. Use **Keep page size (100%)** when the pieces must retain
their physical dimensions. If a piece is too large for its slot, the tool
reports the required stock size.

With **Apply Crop / Scale to each page** enabled, the three upper sections
prepare each piece before placement. For example, prepare a 216 × 303 mm page
with A4 trim and place two pieces at 100% on independently sized press stock.
Clear that checkbox to arrange the original pages from the Page Manager.

Switch between **Page** and **Sheet** to inspect a piece or navigate the
imposed sheets. The pattern chosen in **Finished size** applies to both
N-Up mark options. Piece marks follow individual trim edges and sheet marks
follow the outside of the grid. The defaults are 3 mm sheet margins and
6 mm gutters. Leave room for marks when choosing stock and gutters.
The grid uses the Page Manager selection in displayed order. **All PDF pages**
includes the entire document, as does leaving the selection empty. Run writes
the assembled PDF in one export.

**Cut and stack (single-sided)** deals consecutive page runs into slot piles.
**Cut and stack (double-sided)** emits front/back sheet sides and pairs
consecutive source pages on each physical piece. Its back-side slots are
mirrored within each row for long-edge duplex printing on portrait stock;
print the exported sides in their displayed order. Uneven jobs retain blank
padding, including a blank back for an unpaired final page.

### Crop with the mouse

In the single-page viewer, click the crop icon in the navigation rail and drag
a rectangle over the page. Releasing it asks whether the crop should apply to
the current page or **all pages**, with **Run** and **Cancel**. It cuts the
page roughly to that rectangle and refreshes the view; press **Esc** to leave
the mode or cancel a drag, and **Ctrl+Z** in the viewer undoes the crop.
Saving the document keeps the rough crop. For precise crop margins use
**Crop / Scale** instead.

### Edit existing text

Click the pen beside the ruler to open the text panel to the left of the
page and outline the editable text areas. Click an outline to select its
text. Select individual words to change just those words. Use the search
field at the top of the font list, set the point size, pick a text color
or toggle **Bold** (**Ctrl+B**) and **Italic** (**Ctrl+I**).
A ± marks mixed styles. Clear the field to remove the text.

**Preview** renders the edited PDF page at the current zoom. **Resume editing**
or **Esc** returns to the draft. Click **Apply** or press **Ctrl+Enter** in
the field to commit the change. **Cancel** discards the draft. **Ctrl+Z** and
**Ctrl+Y** undo and redo applied edits from the page. **Ctrl+S** saves the PDF.

The picker includes the standard Helvetica, Times and Courier families,
fonts used on the page and compatible installed fonts found by Fontconfig
(`fc-list`). Some families lack a bold or italic face, and an embedded
subset may only contain the characters already used in the document.

Replacement text is shaped for its script and can wrap within the available
area. The editor uses the original font when the embedded or installed
font has the needed glyphs. It uses a fallback font when necessary. It
preserves the rest of the page and refuses edits that would remove neighboring
text or overrun the available area. Image-only scans, outlined lettering,
hidden OCR text, and text with an unusable glyph mapping cannot be edited this
way. Vertical typesetting is separate from ordinary text rotated on the page
and is outside this tool's editing support.

### Save and convert

Opening files converts supported inputs to PDF, including from the command
line, drag and drop, the multi-file merge preview, and the image-to-PDF tool:

- Images: the installed Pillow readers determine the list, including JPEG,
  PNG, TIFF, GIF, WebP, JPEG 2000, AVIF, QOI, PSD, icons, portable bitmaps,
  TGA, PCX and scientific image formats. Identification-only plugins are
  excluded. JPEG keeps its original compressed data where possible and uses
  only its main picture; multipage TIFF and GIF retain their frames. Numeric
  images use a min/max display range when PDF cannot represent their samples.
- Office/text/vector documents: installed LibreOffice import filters with a
  PDF exporter determine the list. This includes Microsoft and OpenDocument
  documents, templates, macro-capable containers, flat XML variants, Apple
  Pages/Numbers/Keynote, older word processors and spreadsheets, Visio,
  Publisher, CorelDRAW, SVG/SVGZ and supported ebook formats such as FB2.
  Without LibreOffice installed, the picker shows the standard format list and
  opening one names the missing program. File-version support and rendering
  fidelity depend on LibreOffice; accepting an extension does not guarantee
  that every historical variant is readable.
- PostScript, EPS and PostScript-based Illustrator files use Ghostscript and
  preserve vectors and page geometry. PDF-compatible Illustrator files open
  directly. EPUB is an export option, not a LibreOffice input format.

Each converted input gets its own output directory and LibreOffice profile,
so same-name inputs cannot overwrite one another or reuse a stale conversion.

**Ctrl+S** saves the current PDF. **File → Save As (Ctrl+Shift+S)** and the
**Export File** sidebar tool offer the same formats. The sidebar writes a
copy and shows image resolution, quality, and compression controls where
the selected format supports them. It also offers **PDF/X**, converted against
the shop's output intent and opened as a new tab.

- Images: PNG, JPEG, multipage TIFF, WebP, BMP, GIF, JPEG 2000, AVIF, QOI,
  PPM, PGM, PBM, TGA and PCX. The image encoders available in the installed
  Pillow build determine which appear. Resolution is selectable (72–600 DPI).
- Vector/print output: SVG, EPS and PostScript (`pdftocairo`, from poppler).
- Text/web output: UTF-8 text, self-contained HTML and positioned-text XML
  (`pdftotext` / `pdftohtml`, from poppler). These extract existing text;
  scanned pages need OCR first.
- Office output: ODT, DOCX, DOC, flowing-text RTF, FODT, OTT; ODP, PPTX, PPT, FODP,
  OTP; ODG, FODG and OTG (`soffice` / LibreOffice). PDF import reconstructs
  text and drawing objects; the result may differ from the original editable
  document. Writer, Impress and Draw use their respective PDF importers.
  Spreadsheet/table reconstruction is not supplied by these PDF importers.
- EPUB 3 with fixed page layout, using SVG pages from `pdftocairo`. This
  preserves each page visually rather than guessing a reflowable book structure
  ([EPUB specification](https://www.w3.org/TR/epub-33/)).
  RTF uses a flowing HTML intermediate because rotated PDF text boxes do not
  survive a direct conversion to RTF.

All conversions respect the page manager's order, rotations and inserted or
imported pages. While the manager is visible, a partial page selection exports
only those pages, just like PDF Save As. Other formats export a copy and leave
the PDF tab and its edits intact. Formats that hold one page (including SVG,
EPS and the images other than TIFF) produce numbered files for a multipage
selection. The app shows their names before starting and asks before replacing
them. Conversion runs in a cancellable background job; temporary outputs are
staged beside the destination before the batch is published.
