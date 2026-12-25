# Code review progress

This is the handoff for the ongoing bug and code-structure sweep. Read it
before choosing the next section, and update it after each review. A file being
listed here means only the described paths were examined; it does not certify
the entire file or rule out other bugs. Do not equate changed files or passing
tests with complete review coverage.

Use [the file-level inventory](code-review-inventory.md) to choose and track
remaining work. Reconcile it with the current tree at the start of a sweep,
record the actual scope and remaining gaps here, and mark a file complete only
after a systematic review supported by a specific entry. Its initial unchecked
boxes mean file-level coverage has not been established, not that the earlier
targeted work below did not happen. Follow-up fixes may legitimately revisit
reviewed files; explain why rather than counting them as new coverage.

The user prefers sustained sweeps across multiple sections when practical,
with fixes, suitable tests and separate reviewable commits, rather than stopping
after one small change. Preserve the rules in `AGENTS.md` while doing so.

## Coverage recorded so far

### Layout preview pass — 2026-12-25

Reviewed tools/panels/_shared.py and crop_resize.py completely: preview state,
zoom, panning, guides, page track, detail renders, paper selection, metadata and
raster requests, page and N-Up geometry, controls, reset, cancellation and both
runs. Commit 99ff15d.

- A page that could not be drawn was requested again after every answer: 480
  requests in 1.5 s in page view, 1463 in N-Up, all on the one render thread.
  A task now records that it failed and the preview stops asking until the
  document, the view or the render size changes.
- The paper selector looked its label up in the sizes currently offered. Hiding
  or removing the selected size in the settings therefore meant "unchanged",
  without a word. Entries keep the size they were offered with, and the list
  follows the settings when the panel is shown. Preflight had the same lookup.
- A sideways swipe has no vertical part and counted as scrolling up, so it
  turned the page back. With Ctrl it zoomed out, also in the three card grids.
- Page and N-Up previews are split into metadata, geometry and drawing.
  `PressLayout` names what was a four-part tuple. `_nup_sheet_of` keeps the
  page-to-sheet rule beside `_nup_sheet_pages`, and is tested against it.

Preview and written PDF were compared as rasters in 104 cases: turned, cropped,
mixed-size and reordered pages, every content scaling, all four N-Up orders.
None differed, before or after the restructuring. A smaller set is a test.

Limits: guide lines are left out of that comparison, boxes in the file are
covered by the existing tests, and nonstandard UserUnit remains open.

### Viewer host and single-page pass — 2026-12-25

Reviewed tools/viewer/panel.py and single_page.py completely, with callers in
tab.py, manage.py, model.py, window.py and the snapshot code: tab switching,
shortcuts, opening, merging, saving, export, closing, undo, quick crop, text
editing, rendering, zoom, scrolling and cancellation. Commit 176e43c. Each of
these was reproduced before it was fixed:

- Status messages had no display at all, so a failed Ctrl+S looked like a saved
  one. Messages now appear above the page; failed saves open a warning.
- Saving selected pages over their own document reduced the file to those pages.
- An existing file was replaced without asking when Folio added the suffix.
- Closing a tab or the window asked only about text edits. Reordered, deleted,
  turned, inserted or cropped pages were dropped silently. It now asks about any
  page change. **This is a visible behaviour change.**
- Saving over a file changed the pages other tabs, their undo histories and the
  page clipboard had taken from it. They now read a private copy of the old
  version (`PageModel.keep_source`), made only when something refers to it.
- Ctrl+S on a converted, unlocked or merged document, or on a tool's result,
  wrote to a temporary file. It now asks for a destination.
- Closed tabs were never deleted; each kept its widgets and page bitmaps until
  exit. Deletion waits while a drag from that tab is still running.
- A render that finished during a zoom gesture was placed at its old size and
  moved the point under the pointer.
- An all-pages crop ran on the GUI thread: 6.6 s for 300 pages. Crops and merge
  assembly are jobs now. Crops for pages changed meanwhile are discarded.
- A failed merge could leave its tab busy or lose it; it can be tried again.

The key filter is split into claiming, acting and zooming. Page turning, tab
insertion, toolbar state, overwrite confirmation and model rebasing each have
one implementation. Tests are in test_viewer_saving.py.

Limits: with one file open in two tabs, saving the second replaces what the
first saved. Tools writing directly over an open file do not go through this
protection. Drags were simulated, not made with a real pointer. Inserting large
files and extracting selections still run on the GUI thread.

### Worker signal ownership — 2026-12-25

The intermittent native crash became reproducible: test_manage failed 24 of 24
runs with signal 11 after an unrelated change in timing, while the previous
commit passed. A finished job is pruned by the next submit(), which can leave
the worker with the last reference. Its signal object then died on the pool
thread while the GUI thread delivered `finished`. The render thread did the same
with tasks of closed views. Finalizer tracing confirmed the thread.

In afe0740 workers hand these objects back through tools/gui_release.py. With
the two callers reverted the crash returned in 4 of 4 runs; with the fix 12 of
12 passed, and later 48 of 48 runs of eight affected modules. This matches the
earlier traces (posted-event dispatch, idle render queue), but those cannot be
re-examined, so an additional cause is not excluded.

### Print dialog and spooler pass — 2026-12-25

Reviewed tools/printing/dialog.py and spool.py completely, from settings through
preview, vector, bitmap and Qt handoff. Commit 88bbffe.

- Bitmap pages over Qt's 256 MB reader limit (A3 at 600 dpi, A4 at 1200) became
  empty pixmaps: blank sheets, reported as sent.
- Saved and printed PDFs kept the 0600 mode of their staging file.
  `publish_staged` keeps an existing file's mode, or applies the umask.
- With the paper left to the printer, bitmap output ignored Fit and Shrink, and
  a fixed percentage scaled the picture but not the page.
- A shop's local paper label was sent to CUPS as media, a range of ready sizes
  used its lower bound, and more monochrome option names are recognised.
- An unanswered queue query was cached for the session; Print to PDF could
  replace the open source; a Qt failure after drawing began now says to check
  the queue before printing again.

The job itself moved to tools/printing/job.py, without widgets, and takes a
frozen `PrintRequest`. Setup, printer change and submission are split by task.

Limits: CUPS was unreachable, so **nothing was printed**. With unknown paper the
vector path relies on CUPS for scaling. Tray media are not matched for driver
queues that spell tray names differently. The font check compares the first page
only. Publishing over a symlink replaces the link.

### Test runs for the four passes above

Every module ran in its own runner, up to nine at a time.

| Run | Result |
|---|---|
| Print modules, before changes | 151 passed, 1 failed: test_printing_prefs_reopen, a race in its fixed event-loop waits; replaced by `_settle_queries` |
| Before 88bbffe | 242 passed; test_manage crashed with signal 11. **The commit was made regardless**, because the helper script did not report the failure |
| Before afe0740 | 779 passed, 2 failed: a tooltip expectation outdated before this work, and a process check that saw another module's `sleep`; both tests corrected |
| Viewer changes | 3 tests expected the old synchronous crop or patch target; test_export then waited on the new dialogs, twice until its time limit; tests corrected |
| 176e43c | 73 modules, 793 passed |
| 99ff15d | 74 modules, 798 passed, including all of test_app |

The full test_app module finished in every one of these runs. Its earlier hang
was not seen, and its cause was not established.

Inventory reconciled at 97 of 97: the 94 files plus publish.py, gui_release.py
and printing/job.py. This is file coverage, not a statement that Folio is ready
for production.

### Print preview, window and manager pass — 2026-12-25

Reviewed tools/printing/preview.py through selection, layout caching, navigation,
geometry and raster callbacks, error gating, visible sources, painting and
clipping. In cbb453b invalid ranges now empty the displayed selection and
disable printing until corrected. Size preview, vector placement and bitmap
rendering share one scale rule with an explicit output unit conversion.
Extracted size drawing and removed redundant navigation clamps. Dialog range
and spool scaling callers received targeted reads. Both remain unchecked.
Clipping still samples pixels and physical driver margins need press testing.
Nonstandard UserUnit and source changes during preview remain open.

Reviewed tools/shell/window.py through startup, forwarding, activation,
close checks, sidebar placement and preferences. Commit 19a019f removes
the first-item assumption from sidebar construction, disposes parented
settings dialogs after use and clears activation tokens even on exceptions.
Shell, instance, focus and merge checks passed 17 tests. Actual compositor
activation and slow conversions still need desktop testing.

Reviewed tools/viewer/manage.py and page_grid.py through selection, jobs,
source ownership, history, insertion, moves, rendering, virtualization and
export. Named snapshots replace tuple offsets. History actions share stack
management. Paste, blank insertion, file insertion and drag copies use one
PageModel batch insertion. Both export paths protect documents referenced by
undo and redo. Grid drops require a live local card, respect Ctrl at drop,
and preserve redo on unchanged moves. Shift selection follows the anchor UID.
Added tests for history-only sources, foreign text, rotated copies and redo.
Clipboard paths still depend on source revisions across saves and other tabs.
Large file insertion and extraction still run synchronously.

During verification an isolated module failed with a directory-not-empty error after both tests
passed. In e6216d0 the parent owns worker directories through process exit.
Print modules, ownership and hygiene passed 178 tests. The one-process range
run passed both tests. A simulated failed child preserved its return code
and its workspace was removed. Separately test_manage reproduced signal 11
after the snapshot lease submission test. The native trace showed PyQt
posted-event dispatch on the GUI thread with the render queue idle. The
runner now delivers DeferredDelete between cases and directs fault traces
to stderr before workspace removal. Five consecutive isolated manager runs
passed 45 tests each. Another 79 printing-dialog, ownership, model, merge,
navigation and hygiene checks passed. The specific invalid callback remains
unidentified. The full single-process heap issue still needs investigation.

Inventory reconciled at 88 of 94. Remaining paths cover the shared tool
preview, crop/scale, print dialog and spooler, viewer panel and single page.

### Startup and translation pass — 2026-12-25

Reviewed main.py, tools/app.py and all seven package initializers (empty or
documentation only). Checked guarded imports, forwarding, snapshot cleanup,
preferences, startup routing and shutdown. CLI paths are absolute on both
launch paths. Last-file lookup now happens once. Window deletion explicitly
delivers the deferred event after exec. Three subprocess exits verified
destruction before main returned. Forwarded startup and hygiene also passed.
The intermittent manager crash has a separate locking fix in 4cf516f.
Neither test establishes safe shutdown of a worker exceeding its timeout.

Reviewed tools/i18n.py settings and fallback logic and audited the catalog
for duplicates, literal tr calls and format fields. Removed four duplicate
entries and supplied 16 missing translations plus an explicit Thumbnails
entry. Added a hygiene check. Hygiene and shell preferences passed 11 tests.
Dynamic messages and visual layout still need manual checks. Inventory
covers 84 of 94 files. Print preview selection and geometry received a
partial read only.

### Imposition and document ownership pass — 2026-12-25

Systematically read `tools/printing/handling.py`, including poster geometry,
N-up order and orientation, booklet faces, preview layout, intermediate-file
ownership, and the print-dialog handoff. Its three builders now share explicit
page-selection validation: stale, invalid or empty selections fail before
writing output instead of silently omitting pages. The current dialog normally
passes a prepared whole document; this also protects direct callers. Preview
and vector imposition still need an end-to-end `/UserUnit` geometry fix, and
the dialog, spooler and physical printer behavior are not fully reviewed here.

Read `tools/viewer/tab.py` through loading, view switching, print ownership and
atomic saving. Loading now closes its reader, and detects a locked PDF before
accessing its page tree so it reports the password problem accurately. Reviewed
`tools/_base.py` through snapshots, tool layout, job callbacks and output paths.
File-list movement now handles no current row; new tool output paths use the
private per-user temporary directory, reject insecure directory permissions,
and avoid short random names. Existing output in the former shared directory
is intentionally untouched. These output files can still persist until managed
by the user; their lifecycle and cleanup need a separate design. Snapshot
construction and some PDF checks remain synchronous on the GUI thread; job
cancellation can race publication as recorded below. A deeper review of the
tool switch and shutdown interactions remains warranted.

The final focused page-manager, print-handling, miscellaneous-tool and hygiene
run passed 108 tests. An earlier page-manager run crashed with signal 11
partway through; subsequent runs passed. The native crash was not diagnosed
or fixed by this pass.
The inventory records 75 of 94 application files reviewed, not a measure of
overall risk coverage.

### Page boxes, guides and theme pass — 2026-12-25

Read `tools/pagebox.py` through displayed boxes and rotations, affine
transforms, form collision checks, view assembly, edited-page provenance,
quick crop and OCR materialization, tracing the existing tests and callers.
Valid CropBoxes narrower than one point no longer fall back to the full
MediaBox, and sub-point cropped margins are materialized before OCR rather
than exposing hidden artwork. Edited-page provenance now checks revisions of
both the original and the edited source, including ctime, so a same-size
rewrite with restored mtime does not attach old artwork to changed metadata.
These are stat-based checks, not immutable source snapshots; changes after a
check and uncommon PDF structures remain possible. Form-tree collision checks
and pypdf's page assembly are not a full verification of form scripts or
every internal document reference. The broader `/UserUnit` geometry issue
documented below is still open.

Read `tools/viewer/rulers.py` through guide creation, movement, undo, drawing,
and the page-view and layout-preview hosts. Layout preview guide keys now
include the open document, and clearing all guides removes only that
document's page and pinned guides; another document's guides and history are
preserved even if it displays the same source page. Very large sheets now use
coarser ruler tick steps instead of iterating over invisible ticks. Document
identity in the shared preview remains the current PDF path, so separate tabs
for the same path can still share guide state, and closed-document histories
remain in the pane until its destruction. `tools/panels/_shared.py` was traced
only for guide ownership and remains unchecked as a whole.

Read `tools/theme.py` and `tools/shell/style.py` through palettes, generated
stylesheets, registration, propagation and icon/style creation. Invalid theme
values now select the same dark fallback for shell and viewer. Theme callbacks
iterate a snapshot and registrations are deduplicated, so a callback creating
another themed widget cannot extend the current traversal indefinitely.
Visual fidelity across desktop environments and all individual widgets still
needs manual light/dark testing.

The text-edit, visible-page, page-box-rules, miscellaneous-tool and hygiene
modules passed 70 tests; rulers, layout preview, crop, N-up marks and hygiene
passed 68; shell preferences, navigation and hygiene passed 15; page-manager
and print-handling integration passed 61. The application Python inventory
was reconciled and records 72 reviewed of 94 files; that count is not risk or
project coverage.

### Grayscale, N-up and canvas pass — 2026-12-25

Read `tools/panels/grayscale.py` through classification, thumbnail and scan
ownership, scan-to-conversion handoff, Ghostscript retries, visual checks and
staged publication. A stale scan page count previously truncated a longer
source during assembly. Source, converted subset and retry counts are now
checked; a source revision change prevents publication, and a delayed
conversion rechecks the current page-manager snapshot and source revision.
Page-by-page assembly drops the form catalog, so documents with form fields or
widgets now fail rather than lose them; selected pages with annotations also
fail conservatively because Ghostscript may discard or bake them. Existing
destinations remain intact. This may block documents whose annotations could
otherwise be safely handled. Unselected non-widget annotations, links and
document-level metadata have not been comprehensively verified through page
assembly. Colour detection and visual damage checks are heuristics, not proof
of unchanged appearance; the process-wide GC and PDFium lock concern below
remains, and retry subprocesses can hold that lock for a long time. A source
could still change after the final revision check and before publication.

Read `tools/panels/nup.py` through sheet ordering, preparation geometry,
marks, Form XObjects, validation and staged writing, with its crop/printing
callers and N-up tests. The writer now refuses publication if its source was
replaced between measurement and building. A final stat comparison is not an
immutable source snapshot and cannot rule out every concurrent modification.
**Remaining geometry issue:** source `/UserUnit` is not incorporated into
N-up's physical size calculations; automatic stock and 100% placement can
therefore be wrong. Coordinate a fix with crop/scale and print preview/output
before claiming physical-size correctness. Annotation flattening is shared
with booklet and still depends on the underlying appearance renderer.

Read `tools/viewer/canvas.py` through painting, selection, crop, text-edit
and guide interactions. Double-click word selection now uses glyph-item
indices when an item contains multiple characters and does not select text
in crop or text-edit mode. More complex shaped and bidirectional text remains
dependent on the renderer's item order and bounding boxes.

The grayscale, N-up, N-up marks, miscellaneous-tool and hygiene modules
passed 134 tests; canvas selection, crop, text editing and hygiene passed 22.
The inventory was reconciled with the application Python tree and now records
68 reviewed of 94 files; that count is not risk or project coverage. Printing,
crop/scale, shared panel infrastructure and most large viewer/manager modules
remain unchecked as whole files.

### Print content, OCR and prepress verification pass — 2026-12-25

Read `tools/printing/content.py` through annotation selection, printable marks,
form appearance regeneration and fallback, preview preparation and cleanup.
Malformed annotation collections now stop print preparation instead of being
treated as empty. A PDFium flatten result is checked for page count and
remaining annotations before acceptance; if incomplete, the existing stored-
appearance fallback runs. Tests cover malformed entries and a simulated silent
flatten failure. This does not prove that every removed widget was actually
painted correctly, or validate uncommon forms and physical printer behavior.
The dialog, spooler and print geometry consumers remain separately unchecked.

Read `tools/panels/ocr.py` through both backends, source preparation, text
checks, cancellation, staged publication and UI. The Tesseract fallback now
refuses to rasterize an unskipped page with annotations or form widgets, which
would lose interactive content even when the page text probe sees no text.
Skipped searchable pages still retain their forms. A targeted change to
`pagebox.materialize_visible` also rejects cropped pages with annotations:
that transform otherwise moves page content without moving the annotations.
The checks are deliberately conservative; the operator must flatten/remove
interactive content or use a suitable alternative. OCR accuracy, ocrmypdf's
handling of unusual annotations and all malformed documents remain unverified.
The language probe and visible-page materialization remain synchronous in
their respective callers. This does not mark the rest of `pagebox.py` reviewed.

Read `tools/panels/_verify.py` through the in-process probe, worker partition,
result validation, fallback, cancellation and temporary-file cleanup. Its
comparison remains a heuristic, not proof of visual equivalence. The previously
documented process-wide GC coordination and lock-order problem is still open;
this pass does not attempt a speculative GC change. `tools_misc verify_pool
printing_forms hygiene` passed 72 tests, and `tools_misc visible_page
pagebox_rules printing_forms hygiene` passed 65 before the link regression.

Read `tools/panels/_prepress.py` across bleed, font, resolution, transparency
and layer checks and their preflight/PDF/X callers. Image resolution and bleed
now account for page `/UserUnit`, and inline images are measured even without
XObject resources. Tiling-pattern image placement remains unmeasured, so such
resources conservatively make the check inconclusive; unused patterns can cause
that warning and scanning pages without XObjects now takes additional work.
Non-normal blend modes count as transparency, and layer summaries honor a
default-off base state and explicit on/off lists. Ambiguous base states are
rejected instead of guessed. Layer usage applications, annotations, Type 3
glyph images and other unusual resource paths still need deeper measurement;
the checks do not certify a PDF/X file or press output. The layer reader is now
closed deterministically. Prepress/PDFX regression coverage includes user units,
inline images, pattern uncertainty, blend modes and default-off layers;
`tests/run.py pdfx prepress_images hygiene` passed 49 tests.

### Page preparation and sidebar output pass — 2026-12-25

Read `tools/panels/_press_boxes.py` and `_crop_controls.py`, tracing displayed
page geometry, bleed and trim containment, placement, marks, selection,
annotation flattening and staged publication through Scale/Crop and N-Up.
QPDF can leave a selected printable annotation unflattened when it lacks a
usable appearance; layout would then move page content while the annotation
stayed at its old coordinates. The operation now rejects that case before
publishing, and a regression confirms that an existing destination survives.
Selected non-printing annotations can still remain at their original coordinates
after a layout transform; their desired editing/display behavior needs a
separate design. Unusual form hierarchies, annotation types and all physical
press output are not proven by this pass. The larger `crop_resize.py` and
`nup.py` consumers remain unchecked as whole files. Crop, N-Up, booklet-preview
and hygiene tests passed 84.

Read `tools/panels/compress.py`, `page_numbers.py` and `export_file.py`,
following captured settings, preview ownership, source snapshots, conversion,
cancellation and staged output into the shared export pipeline. The compression
panel formerly changed to stream-only compression silently when the selected
Ghostscript executable was missing. It now honors the selection and reports the
missing program; its missing-program hint and result title are translated. A
regression checks that the old destination is preserved. Compression, manager
and hygiene tests passed 79; visible-page and export tests passed 35. The
compression integrity check is heuristic, the page-numbering publication race
remains, and font coverage for arbitrary prefix/suffix characters needs review.
The export wrapper review does not certify every format converter or PDF/X.

### Crash-report dialog pass — 2026-12-25

Read `tools/shell/crash_report.py` through exception classification, GUI-thread
dispatch, duplicate suppression, dialog actions and previous-session reporting,
and traced its logging hooks. Duplicate suppression used only exception type
and message, so distinct failures with identical messages could be hidden from
the operator. It now also includes the innermost traceback location; a child
process test covers two locations, while the existing repeated-fault test keeps
the dialog limit in place. Failures remain in the log after dialog suppression.
`tests/run.py crash_report hygiene` passed 20 tests.
The shared cross-process native-crash mailbox and log rotation races described
below remain unresolved; the dialog cap intentionally limits later reports.

### Render pipeline and colour-tool pass — 2026-12-25

Read `tools/render/raster.py`, `region.py`, `images.py`, `form_appearances.py`
and `queue.py`, tracing page and thumbnail tasks, bitmap ownership, progressive
render cancellation, text geometry, form repair, cache reuse, source leases
and queue shutdown. A failed thumbnail used to cache its numbered error image
as a successful render, preventing retries. Error presentation is now separate
from cacheable output. A task raising out of the queue is also marked cancelled
so retained task references cannot suppress future work. Regression tests cover
both failure paths. These fixes permit a later request to retry; they do not
schedule an automatic retry. A source change can still span geometry, pixels
and text, and a region can retain partial character boxes until its next render.
Form repair intentionally handles only recognizable blank text appearances;
unusual authored appearances, native failures and every cancellation timing are
not proven by this pass. Bounded shutdown remains an open lifetime concern.

Read `tools/panels/_colour.py`, `_icc.py` and `colour_profile.py`, including
profile resolution and staged installation, histogram classification, CMYK
conversion, damaged-page recovery, publication and reporting. The CMYK tool's
post-conversion check only examined top-level images; it could miss RGB vector
content and nested artwork. It now reuses the shared colour-space scan, reports
unknown spaces as inconclusive, and preserves an existing output if the scan
fails. The inspection report no longer labels a CMYK file press-ready. Tests
exercise nested vector RGB, unknown inline images, a CMYK case and scan failure.
The scanner is heuristic, can report unused resources and does not establish
press readiness or fully classify ICC, indexed, spot and inline colour spaces.
ICC installation checks the header's colour-space and signature, not full ICC
validity or whether the selected profile matches its stated press condition.
Colour inspection still scans on the GUI thread; moving it to an owned job is a
future responsiveness improvement. The shared scanner and its consumers were
followed for this work, not reclassified as universally complete.

`tests/run.py render placeholders hygiene` passed 51 checks with the queue
exception regression; `tests/run.py tools_colour pdfx hygiene` passed 88 before
the additional inspection and failed-scan tests, and `tools_colour hygiene`
passed 54 with those additions.

### Prepress image and imposition pass — 2026-12-25

Read `tools/panels/_images.py` end to end and traced its use in PDF/X export.
The optional early image separation used to guess sRGB for calibrated RGB and
unreadable embedded profiles, reuse transforms by temporary object identity,
and convert images with masks that can depend on their original RGB samples.
It now leaves calibrated, unreadable-profile and masked images to Ghostscript,
and keys transforms by the actual source profile. DeviceRGB is also left alone
when a `/DefaultRGB` can change its meaning in resources; that conservative
scan checks cancellation and is skipped when there are no eligible DeviceRGB
images. Removed duplicate document closing and corrected the explanation of
what happens on write failure. Four regression tests cover masks, profiles,
default resources, transform identity and cancellation. The prepress-image,
PDF/X, viewer-control and hygiene run passed 145 tests; after skipping the
unneeded resource scan, the targeted image, PDF/X and hygiene run passed 11.
The optimization still uses a measured sRGB-to-CMYK approximation for plain
DeviceRGB, and these tests do not establish colorimetric equivalence on every
profile or printer. Unusual PDF features need further interoperability tests.

Read `tools/panels/_imposition.py` through source-page validation, visible
boxes, matrices, annotation flattening, booklet ordering, staging and cleanup;
existing N-Up and booklet tests cover selected geometry and failure cases.
This does not mark its larger N-Up, booklet and print consumers as fully
reviewed, nor prove uncommon annotation appearances or physical output.

### Viewer controls pass — 2026-12-25

Read shared viewport, navigation, dimension, box-overlay, grid-shortcut and
scrollbar helpers, tracing their consumers in the page view and sheet preview.
Qt scrollbars have a signed 32-bit range; the combined track for a very long
document at deep zoom could exceed it and raise an overflow. The common track
now scales its scrollbar positions only when necessary and both views decode
the same mapping. A regression covers a 50,000-page synthetic track, its end,
and return to an unscaled document. At extreme sizes the bar's granularity is
necessarily coarser; exact pixel scrolling remains unchanged for normal-sized
tracks. Scrollbar, navigation, zoom, rulers, crop, N-Up and hygiene tests passed
115. A follow-up test exposed rounding down to the previous page when a slot
is not divisible by the track scale; the correction and 32 scrollbar,
navigation, zoom and hygiene checks passed. Monitor changes, native window
styles, full guide/history behavior and
the views using these helpers still need their own platform and integration
review; no complete `single_page.py`, `_shared.py` or `rulers.py` pass is
claimed here.

### Shared infrastructure pass — 2026-12-25

Read `tools/jobs.py` end to end and traced panel submission, callbacks,
cancellation, subprocess watching and source leases. Cancellation remains
cooperative and shutdown waiting is bounded; a queued callback or a worker
that outlives widget teardown still requires receiver guards. Child termination
does not guarantee termination of a separately spawned descendant process.
The registry marks a job finished just before its `run()` returns, so its
precise QRunnable lifetime at concurrent pruning remains worth investigating
alongside the native heap fault; tests of normal lifetime are not proof for
all Qt teardown interleavings.

Read `tools/pdf_access.py` through encryption classification, private-file
creation, failure cleanup, leases and shutdown. Tests cover private modes,
wrong passwords, failed removal and several reader lifetimes. Reader coverage
is not exhaustive, and retained decrypted page sources can live until exit.

Read `tools/logging_setup.py` through rotation, exception hooks, crash mailbox,
Qt messages and shutdown. Disable faulthandler before closing its output: it
keeps a raw file descriptor that otherwise could be reused by an unrelated
file during later shutdown. Crash handling is no longer active after this
cleanup; the shared multi-process crash mailbox can still lose or mix reports.
Platform-specific logging and concurrent log rotation remain unverified.

Read `tools/render/document_cache.py` and `tools/render/caches.py`, including
document checkout/retirement, page and revision caches, locks, eviction and
form repair. Render tasks now pass the file revision observed before work to
the screen caches; an output whose source has since changed is rejected rather
than being labelled with the new file revision or replacing a newer entry.
Those tasks also use a fresh revision when selecting cached source pixels,
so an old thumbnail from the short stat cache cannot be promoted under a new
revision. Regression tests cover thumbnail and full-page paths. This does not
make the whole render an immutable snapshot: geometry or callbacks can still
span a replacement, and the short revision-stat TTL can temporarily return an
old cache entry to other callers after an external modification. The rest of
the render queue and rendering paths have not been marked fully reviewed.

The logging, crash-report, temporary-ownership, cancellation, Ghostscript
pool, rendering and hygiene modules passed 127 tests. Render, merge-preview,
crop, N-Up and hygiene modules passed 152 tests after the cache changes. These
checks do not resolve the native heap fault or prove physical printer output.

### Printer preferences pass — 2026-12-25

Read `tools/printing/prefs.py` end to end and traced printer-list selection,
per-queue restoration, immediate duplex changes and successful-job saving in
the dialog. Added coverage for filtering job-specific fields and restoring
the effective paper choice from the legacy setting. The preference, queue
default, reopen, asynchronous restore-race and hygiene modules passed 18
tests. This marks the storage helper reviewed, not the dialog, CUPS discovery
or hardware behavior. Persistence failures are logged and do not stop a
print; simultaneous independent app processes can still overwrite each other's
whole per-printer settings store.

### Launch and input pass — 2026-12-25

Read `tools/shell/instance.py` from forwarding through socket connection
ownership, framing, activation tokens and listener startup. A second window
previously removed the live first window's socket unconditionally, for example
when a filename could not be represented by the newline protocol. Startup now
tries to listen first, preserves a reachable or indeterminate listener, and
only attempts stale-socket removal after a refused connection. Completion is
also guarded against duplicate disconnect handling. Real local-socket tests
exercise a live listener and a stale socket; three focused app tests exercise
two-process forwarding, chunk framing and socket-wrapper lifetime. The tests
now put their socket paths inside the private test directory, avoiding
collisions with another application instance or a previous test run.

The protocol still has no acknowledgement or length framing, so a truncated
multi-file request may look complete. Stale-socket probing and removal are not
atomic: another process can start in between. An incompatible protocol change
needs an older-instance transition. These limitations, other launch paths and
the logging/crash mailbox race remain open. Real Unix-socket tests ran outside
the sandbox because it can reject socket binding; 15 instance, selected app
and hygiene tests passed there. The ordinary instance, shell-preference,
printing-wheel and hygiene run passed 19 tests.

Read `tools/shell/inputs.py`, including delayed numeric selection, deleted
widgets, wheel routing and popup exceptions, and traced its application-wide
installation. The existing preference and wheel tests cover selected paths;
native platform-specific focus and wheel behavior is not exhaustively tested.
Only the two helper files are marked reviewed, not their UI consumers.

### Document pipeline pass — 2026-12-25

Systematically read `tools/viewer/model.py`, including page identity, foreign
sources, selection, movement, copies, rotation and deletion, and traced its
history integration in the manager. Added model tests for independent source
and rotation identity, reordering and range parsing. Also read the small
`tools/viewer/tab_base.py` parent walk and `tools/printing/progress.py` event
construction and traced progress through the print workers and dialog. These
three files are marked reviewed; their manager, history, print dialog and
spool consumers are not thereby considered completely reviewed.

Read `tools/multi_open.py` through classification, image frames, EXIF,
converters, cancellation and temporary directories. Read `tools/export.py`
through format selection, view snapshots, format-specific conversion, staged
publication, rollback and recovery. Their existing tests exercise supported
encoders, document conversion, cancellation, stale pages, form preservation
and publication failures. Both files are marked reviewed, with limits: input
conversion can still block while an image is decoded; file revisions can
change during an operation; export cannot protect files open only in a
different tab; uncommon filesystem behavior and format fidelity need further
testing. A source change after capture remains a broader open issue.

Read `tools/ghostscript.py` and traced chunk planning, output ordering, PDF/X
metadata and callers. Chunk assembly now checks cancellation before merging,
between pages and after the save; chunk files are still cleaned on every exit.
The pikepdf save itself is not interruptible, and a cancellation after it
finishes can leave the caller's staged output for its cleanup code. Tests
cover cancellation before and during assembly without replacing existing
output. Also reviewed `tools/paper.py` catalog, custom and hidden sizes,
validation and resolution, supplementing the previous paper-settings pass.
These files are marked reviewed; physical printer, ICC and platform-specific
Ghostscript behavior remain unverified.

`page_model`, `gs_pool`, cancellation, export, input-format and hygiene modules
passed 88 tests. Colour, PDF/X, miscellaneous tools and hygiene passed 120;
print-progress and page-manager modules passed 43. The known general panel
publication race and page clipboard snapshot issue remain open.

### Prepress settings pass — 2026-12-25

Read `tools/shell/settings.py`, tracing preference loading, bounded numeric
settings, save/cancel actions, cache budgets, paper-list changes and ICC
installation to their underlying services. The prepress resolution explanation
incorrectly claimed vectors and text remain unaffected on pages rasterized
for PDF/X-3. German and English now say those pages become pixels and that
PDF/X-4 retains transparency. The settings file is marked reviewed; PDF/X
conversion, profile validation and paper catalog behavior still have their
separate limits elsewhere in this ledger. QSettings persistence and the
dialogs have not been checked on every supported desktop platform. The paper,
PDF/X, shell-preference and hygiene modules passed 68 tests, including the
paper-related print modules matched by the runner.

### Colour and ownership pass — 2026-12-25

Systematically read `tools/temp_ownership.py`, `tools/source_lifetime.py` and
`tools/leased_render.py`, tracing snapshot and unlocked-file retirement,
leases, failed removal, render execution and queue discard. The existing
ownership tests exercise cancellation and tab closure for several readers.
These modules are marked reviewed; the audit does not establish that every
independent reader takes a lease, that ordinary files cannot change, or that
the bounded shutdown waits cover a stuck worker. Untagged temporary files and
uncertain process owners are deliberately retained. PID reuse can postpone
orphan cleanup; the private-directory check is not a defense against another
process running as the same user.

Read `tools/input_formats.py`, including Pillow decoder detection, registry
parsing, PDF-capable Office services and fallback classification, and ran its
conversion tests. Installed codec and LibreOffice combinations on other systems
have not all been tested. Also read `tools/colorspace.py`, tracing resource,
form, pattern, shading and content scans, cache ownership, cancellation and
classification. An image without a declared colour space may have an embedded
JPX colour specification, so it now prevents a grey-only classification; an
image mask still inherits its drawing colour. The scan is conservative and
heuristic: inline images are not parsed, unused resources can over-report, and
the byte-level operator search is not a full PDF interpreter. A viewer label
can still describe known spaces even when an unknown space is present. Neither
the entire grayscale workflow nor all unusual PDF features were reviewed.

A targeted merge-grid pass fixed a shared-cache timing case: a thumbnail
produced after a card was created is now applied to that card instead of
leaving it blank when scheduling is skipped. `temp_ownership`, `render`,
`merge_preview` and `hygiene` passed 96 tests; `tools_colour`, `input_formats`
and `hygiene` passed 66. The merge view remains unchecked as a whole.

### Shared preview and numbering pass — 2026-12-24

Systematically read `tools/preview_status.py`, `tools/thumbnail_size.py` and
`tools/page_numbering.py`, and traced their consumers in the viewer, merge,
grayscale and page-number export paths. The review covered status updates and
theme registration, screen-size fallback and bounds, numbering skips and
substitution, and all six placement choices. Filename labels and tooltips now
display markup-like names literally. Tests cover screen-size fallback and
bounds, the status label, and numbering previews and exports on cropped and
rotated pages (`thumbnail_size`, `scrollbar`, `visible_page`, `hygiene`: 20
passed). Physical visual appearance for every platform and all six placements
was not independently verified. These three small files are marked in the
inventory; their consumers are not thereby considered fully reviewed.

A partial pass through `tools/shell/crash_report.py` and `tools/logging_setup.py`
found that a multi-thread native traceback was being treated as proof of a
specific crash cause. Hints now identify references without blaming the PDF
or a particular Qt lifetime error. Missing-file diagnoses use the missing
path's basename before claiming an executable is missing, including named
poppler and CUPS programs. `crash_report`, `scrollbar` and `hygiene` passed 23
tests. The logging/crash lifecycle is not fully reviewed: multiple concurrent
application processes share a crash mailbox and rotating log, and startup can
truncate the mailbox while another instance is alive. A safe per-process design
must preserve old crash reports and avoid claiming a live process's file.

### Conversion-verification pass — 2026-12-24

Systematically read `tools/pageverify.py` and traced in-process and subprocess
callers through `tools/panels/_verify.py`. Reviewed page indexing, geometry and
pixel comparison, callback failures, worker output and document ownership.
Each page and bitmap now closes explicitly after its pixels have been copied;
both documents are registered for cleanup as soon as they open, including if
the second open or a close fails. The in-process caller holds `PDFIUM_LOCK`; a
worker uses its own process. Failure-injection covers bitmap and page cleanup.
`verify_pool`, `tools_colour`, `pdfx` and `hygiene` passed 103 tests.
The pixel comparison remains a low-resolution gross-damage heuristic, not a
proof of visual or colour fidelity. The wider GC/lock and subprocess lifecycle
in `_verify.py` remains a follow-up; only `pageverify.py` is marked reviewed.

A follow-up uses the same explicitly owned bitmap/page renderer for individual
grayscale retry comparisons. Worker job files are registered for cleanup before
JSON is written, so a failed write cannot leave a partial job in temp storage.
The view-snapshot identity check also closes its pypdf reader. These are
targeted ownership fixes, not complete reviews of `_verify.py` or `_base.py`.

### Test temporary-store isolation — 2026-12-24

The page-manager orphan-sweep test could inspect the normal shared temp store:
an unisolated run failed on another process's retained snapshot, and its sweep
could remove snapshots whose owner was gone. Its fixture now uses a dedicated
directory. More broadly, `tests/support.py` creates a private per-process temp
root before importing the app and passes it to subprocesses; it also forces the
test log directory inside that root. The module runner cleans the root before
its deliberate `os._exit`. Targeted manager, temp ownership, verification,
logging, crash-report and hygiene modules passed 105 tests in an additionally
isolated outer temp directory. This does not resolve the known full-app test
hang or native heap fault; abnormal test termination can leave its private
temporary directory behind.

### Placeholder and crop-mark pass — 2026-12-24

Systematically read `tools/render/placeholder.py`, traced displayed-page
resolution into print and grayscale previews, and checked shared painter state,
pending renders and reordered-source labels. The placeholder module is marked
reviewed; its callers and render pipeline are not thereby considered complete.

Read `tools/panels/_cropmarks.py` and traced its strict page marks, N-Up piece
marks, stock edges and preview/export segment reuse. Legacy marks now handle a
rectangle iterator correctly and reject mismatched rectangle lists instead of
silently dropping marks. Strict registration marks report insufficient stock
space instead of silently omitting crosses; non-strict N-Up piece marks retain
their existing ability to omit marks in tight gutters. Crosses are now checked
as pairs against stock and neighbouring artwork, so an obstructed cross is
omitted as a whole; both N-Up and the helper share the stroke-clearance rule.
`tools_crop`, `nup_marks`, `tools_nup`, `placeholders` and `hygiene` passed 88
tests, and 13 targeted checks passed after consolidating the cross logic.
The helper is marked reviewed; its upstream geometry, downstream production
and physical cutting workflow have not been comprehensively verified.

### Shared application-state pass — 2026-12-24

Read `tools/app_state.py` and traced document changes, page notifications,
overlay ownership, appearance settings, palette updates and result opening to
their consumers. The result status previously claimed a file was opened even
when `PdfTab` failed and the viewer reported an error. Success is now emitted
by the viewer only after the result tab opens. Focused tests cover that failure
and success, overlay ownership and repeated page selection. `merge_preview`,
`visible_page`, `tools_misc` and `hygiene` passed 81 tests; the new app-state,
result-opening and hygiene checks passed 8. The state module is marked reviewed;
its consumers and all cross-thread state transitions have not been audited.

After the temporary-store, verification and crop-mark changes, the full
isolated-module suite excluding the known-hanging full `test_app` module passed
683 tests. This was before the subsequent application-state change, which was
checked with the targeted tests above. It does not resolve the native crash or
replace physical-printer validation.

The recorded review work begins with `6e5f170` and continues through the
entries below. Older commits may contain further reviews, but their scope has
not been reconstructed here.

| Area | Examined and fixed | Important limits |
| --- | --- | --- |
| Render cache and queue | Revision-cache bounds and locking; document-handle/page-cache ownership; dropped-task cancellation and queue ordering. File revisions now include device, inode and change time, and the document cache retries a bounded number of times if a file changes while PDFium opens it. Retired page wrappers remain owned until document closure under PDFIUM_LOCK. | Screen revision checks use a 100 ms cache. Render results can still race a source change while they are being drawn or published; more work is needed to bind geometry, pixels and text to one stable input revision. The rest of raster, region, image, appearance and viewer-render behavior still needs a systematic pass. |
| Render metadata and text boxes | Reviewed `region.py`, `raster.py`, `images.py`, form-appearance recovery and the full-page cache interaction. Protected page-size and character caches with a lock outside pdfium/revision locks; failed or partial character reads are retried and are not retained inside full-page bitmap cache entries. | This was a targeted pass, not an exhaustive audit of raster geometry or form appearances. A permanently malformed character can cause repeated text extraction and full-page rendering; region-render results can retain partial character boxes until the next render. |
| Input conversion | Image orientation, dimensions and cancellation in `tools/multi_open.py`; single-image opening now uses the same isolated converter as other single/batch input and cleans its work directory on failure. Converted sources are retained until process exit so copied pages remain usable. | This was not a comprehensive audit of every input format or open path. Single-file conversion still runs synchronously. |
| Paper and jobs | Saved custom paper validation; bounded subprocess worker threads and timeout handling; recovery errors after cancellation. | Other settings, job lifecycle and concurrent interactions remain to be examined. |
| Shared panel job lifecycle | Traced `BasePanel.run_async` completion, cancellation and consecutive jobs. Completion is idempotent and tied to the job that produced it, so a prior job's queued `finished` cannot restore controls during a new job. Failed submission restores the panel and removes a never-started job from the registry; late callbacks check whether Qt has deleted the panel. A stop message no longer claims no output was written when publication might have won the race. | Publication and cancellation are not atomic for general panel jobs; the operator must check for output after stopping. Other registry lifetime, shutdown and job consumers still need review. Shared tool panels are not necessarily children of the document tab, so tab closure does not automatically cancel their jobs. |
| Paper preferences and numeric settings | Traced paper visibility from the prepress dialog through the shared size catalog: hidden custom sizes are excluded from offers but remain resolvable, and list rebuilds retain unsaved visibility changes. Stored RAM percentages and PDF/X image DPI are checked against the UI's ranges before use. | This covers paper visibility and two numeric preferences, not all settings or paper-related UI paths. Adding/removing custom sizes still takes effect immediately by design. |
| ICC profile installation and catalog | Installation stages and checks the copied profile before replacing an existing one, including when the selected source is the installed profile itself. Truncated headers and impossible description-tag counts are rejected. Removed FOGRA47 and CGATS21 CRPC6 profiles from the FOGRA52 and GRACoL 2006 filename aliases: those are different conditions. Evidence: [ECI's FOGRA47 profile description](https://www.henningsons.se/wp-content/uploads/2024/01/PSO_Uncoated_ISO12647_eci_info.pdf) and the [ICC characterization registry](https://registry.color.org/cmyk-registry/). | Header inspection establishes the declared colour space, not full ICC validity or the claimed printing condition. A profile previously installed under the expected filename could still be the wrong condition and must be checked separately. Other settings and profile conversion behavior remain incompletely reviewed. |
| Colour scan and verification | NUL-separated PDF colour operands; incomplete scans treated as unknown; verification document cleanup on open failure. Colour scans now follow tiling patterns and shading colour spaces; inline images conservatively prevent a grey-only classification. Shared colour caches synchronize lookups and bounded eviction across workers. Conversion verification rejects a changed displayed page size before resizing rasters for pixel comparison, and falls back to local verification if worker responses omit or mismatch their assigned pages. Colour inspection reports view-snapshot preparation failures in the tool. | Inline images are not parsed, and the conservative token search can classify ordinary content as unknown; unused pattern and shading resources can over-report colour. This checks displayed width and height, not every page-box coordinate or every verification algorithm. Other colour classification and resource paths are not fully audited. |
| Prepress image resolution | Traced image-resolution reporting and PDF/X passthrough. Resolution scanning follows nested form XObjects and their placement matrices, treats page rotation as resolution-invariant, and includes sub-point placements. The PDF/X passthrough check scans every page and propagates parsing failures rather than accepting an incomplete scan. Preflight now reports a failed image scan and marks a report incomplete when bounded press checks cover only the first 200 pages. | Inline images, patterns and other less common content paths were not audited. |
| Prepress fonts and transparency | PDF/X conformance now checks fonts on every output page, while advisory preflight keeps its 200-page bound and reports unreadable font resources as a problem. Font and transparency scans follow nested form XObjects and patterns and handle shared or cyclic resources. Every descendant font is checked; Type 3 glyph streams are recognized as embedded and their font resources are inspected. Unreadable transparency is reported instead of called absent. | Annotation appearances and other uncommon resource paths still need review; this remains a structural check, not PDF/X certification. Transparency scanning is bounded to 200 pages and can over-report resources that a page never uses. |
| Grayscale cancellation | Cancellation now propagates through batch and individual retries, failed retry files are removed, and assembly checks cancellation before publishing the staged output. A cancelled scan clears its in-progress flag so the tool can scan again, and snapshot preparation failures are reported from the scan path. | This was a targeted cancellation/cleanup pass; the full grayscale conversion and verification lifecycle still needs review. See the PDFium/GC follow-up below. |
| Shell and plugins | Single-instance message framing; read-only plugin discovery. A forwarded launch exits before temporary-file cleanup. View snapshots and decrypted files carry a process ID; startup sweeps only tagged files whose creator is definitely gone. Failed unlocking removes its incomplete temporary file. Decrypted sources used by panel jobs, grayscale and sheet-preview thumbnails and metadata, print preview, print preparation, font checking, Save As, numbered split and orientation-selection jobs are leased until the reader finishes; copied decrypted pages retain their source until shutdown. Closing one of two tabs showing the same decrypted path leaves it available to the other. | Most shell, settings, input handling, crash reporting and plugin behavior remain unchecked. Other independent readers and print interactions have not been comprehensively audited. Legacy untagged files are retained because their owner cannot be established; these may include decrypted documents and require manual cleanup after all older instances are closed. PID reuse can delay cleanup. Non-POSIX platforms retain orphaned files rather than guessing process liveness. |
| Page selection and viewer workers | Bounds for large page-selection ranges in `tools/viewer/model.py`. Text editing, page-box and colour-space jobs lease unlocked inputs through worker cleanup; fast colour jobs have their completion callbacks connected before submission. A failed page-box read can be retried. | Most of the viewer, page manager, text editor, tab and drag/drop code remains to be swept. Other viewer render tasks still need a source-lifetime audit. |
| Page-manager opening and extraction | Traced model mutations, manager history and the two selected-page-to-tab paths; consolidated opening so a move removes pages only after the destination opens. Selected-page extraction now uses the staged tab writer and refuses to replace a source used by the current view. | This was a targeted pass, not a complete undo, save, clipboard or cross-tab audit. See follow-up findings below. |
| Page-manager numbered split | Consolidated split-each and split-every-N into one tab-owned background job. Captures selected page sources and turns, confirms replacement, protects the current model's sources, rejects missing pages, stages every output and uses export's rollback/recovery publication. | Protection is limited to the current model's sources, not every open tab; source files can still change after the job captures their paths. |
| Page-manager insertion and IDs | File insertion now copies and validates inserted PDFs before changing the model, retains their source files across tab and undo lifetimes, and preserves existing page IDs and sources. Manager undo/redo never reuses a previously allocated ID, protecting single-page edit commands. | Inserted PDF copies are retained until process exit and are copied synchronously on the GUI thread; large imports and disk usage need further work. |
| Page-manager and single-page history | Single-page crop/text source changes now update the source mapping in manager undo and redo snapshots, including temporarily deleted pages. This prevents a manager undo from resurrecting or erasing an independently undone or redone page edit. | This addresses source mapping conflicts; guide history, save/rebase interactions and other history branches were not exhaustively audited. |
| Rough-crop temporary sources | Cropped one-page PDFs now live in a private process-owned temporary directory, so copies and undo history can use them across tabs and normal process exit removes them. | Sources remain until process exit, and a crash or forced termination can leave the directory behind. Older standalone `folio_quickcrop_*.pdf` files are not swept. Applying a crop to all pages still performs the work synchronously. |
| Shared tool view snapshots | Traced `ensure_view_snapshot` failures and empty page-manager views: a failed snapshot or empty view now stops the operation instead of returning the unedited source; incomplete snapshot files are removed. The shared writer rejects stale source-page indices before saving, snapshotting or moving pages. Cache signatures include revisions of the base and referenced foreign files, and assembly fails if a revision changes during the write. Sidebar background jobs and grayscale preview thumbnails lease managed snapshots through completion or queue removal; retired snapshots are removed after the final lease. | This covers `BasePanel.run_async` callers that declare their source and grayscale thumbnail requests, not necessarily other independent render-queue tasks or changes to original files after a worker starts. Source revisions use file metadata rather than content hashes. See shell entry for cross-process cleanup limits. |
| File-card tab drops | Traced file-card and page-card tab drops plus tab insertion. File-card transfers now require all selected files to be available and the destination to open before removing anything from the source; a failed move leaves its selection/history in place. | Other tab interactions, shortcut routing and file changes after the destination opens still require review. |
| Print settings restoration and named stock | Reviewed per-printer preferences and the queue restore path. Malformed tray values and out-of-range numeric fields are ignored safely; incomplete custom-stock dimensions no longer select a guessed sheet. When a locally named custom stock is sent to CUPS, the job now names its actual dimensions in feed axes instead of assuming the local name is a queue media name. | Printer discovery, capabilities, preview, output geometry and spool handoff still need a systematic pass. Names beginning with `Custom.` collide with the CUPS dimension syntax and are not reliably usable as local stock names. Physical-printer behavior was not tested. |
| Booklet and N-up imposition | Mixed-size unscaled booklet geometry, annotation flattening checks, and staged booklet publication. Booklet and N-up reject invalid source page indexes instead of silently publishing empty slots; intentional `None` padding remains supported. | Geometry, marks, all ordering modes and the wider crop/scale pipeline have not received a complete review. A source may still change between geometry measurement and output generation. |
| Document export | Snapshot completeness and visible boxes; per-page render isolation; EPUB reader cleanup; overwrite confirmation for dangling symlinks; rollback, recovery and cancellation during publication. | Format-specific fidelity, uncommon filesystems, concurrent filesystem changes and other UI paths still need review. |
| OCR | Both backends now produce a staged PDF, validate its page count and check cancellation before publication. `ocrmypdf` runs through the cancellable job runner; the Tesseract fallback renders one page at a time through cancellable `pdftoppm`, skips rendering already-searchable pages, and retains skipped form fields. Removed the unused `pdf2image` dependency. | PDF materialization and the language-list probe remain synchronous within the worker, and the PDF writer still holds accumulated output data. OCR accuracy, unusual forms and all backend-specific error cases were not exhaustively audited. |
| Other tool output | Staged publication for forms, CMYK, compression, PDF/X and page numbering; page-count validation where fixed. Page numbering now captures settings on the GUI thread and stamps in a cancellable background job, leasing its view snapshot until completion. | These changes reviewed specific failure paths, not the full implementation of those tools. Numbering checks cancellation before publication, but like other panel jobs has a small race between that check and publication. |
| Form fields and ownership | Loaded form fields are bound to the active page model and source revisions. Late reads from another view are ignored, and saving checks the context both before and after the file dialog. Button fields use the PDF's actual checkbox export value or radio choices; push buttons are not written as values, and missing or inconsistent button states stop loading. Choice controls preserve export values and their displayed labels; read-only and signature fields are not offered for editing. Unsupported multi-select and list boxes with distinct export labels are rejected rather than silently overwritten. | Signature validity after modification, uncommon field types and flattening were not comprehensively reviewed. Existing controls can remain visible after a tab switch, although saving stale values is rejected. A source may still change after a worker starts, and snapshot lifetime remains a shared follow-up. |

The printing suite passed 120 tests during the imposition work; affected
print-imposition and handling tests were rerun after the booklet publication
change. Export, cancellation and hygiene tests passed after the latest export
work. This is historical validation, not a claim about future changes.

The page-manager opening and extraction changes passed `tests/run.py manage`
(24 tests), `tests/run.py merge_preview` (27 tests) and `tests/run.py hygiene`
(5 tests). The full suite was not run.

The numbered split changes passed `tests/run.py manage` (25 tests),
`tests/run.py export` (24 tests), and `tests/run.py hygiene` (5 tests).

The insertion and ID changes passed `tests/run.py manage` (28 tests),
`tests/run.py crop_draw` (5 tests), `tests/run.py text_edit` (8 tests), and
`tests/run.py hygiene` (5 tests).

The history synchronization changes passed `tests/run.py manage` (30 tests),
`tests/run.py crop_draw` (5 tests), `tests/run.py text_edit` (8 tests), and
`tests/run.py hygiene` (5 tests).

The render metadata changes passed `tests/run.py render` (26 tests),
`tests/run.py viewer_zoom` (17 tests), `tests/run.py tools_booklet_preview`
(5 tests), `tests/run.py tools_nup` (30 tests), and `tests/run.py hygiene`
(5 tests).

The file-card transfer change passed `tests/run.py merge_preview` (28 tests)
and `tests/run.py hygiene` (5 tests).

The OCR changes passed `tests/run.py tools_misc` (21 tests), a further focused
page-render cancellation test, `tests/run.py cancel` (15 tests),
`tests/run.py hygiene` (5 tests), and `bash -n install.sh`.

The grayscale cancellation changes passed `tests/run.py tools_colour` (41
tests), `tests/run.py cancel` (15 tests) and `tests/run.py hygiene` (5 tests).

The print-settings restoration changes passed `tests/run.py printing_prefs`
(12 tests across isolated modules) and `tests/run.py hygiene` (5 tests).

The conversion-geometry verification change passed `tests/run.py verify_pool`
(15 tests), `tests/run.py tools_colour` (41 tests), `tests/run.py tools_misc`
(22 tests), and `tests/run.py hygiene` (5 tests).

The single-image input path change passed `tests/run.py input_formats` (13
tests), `tests/run.py merge_preview` (28 tests) and `tests/run.py hygiene`
(5 tests).

The paper and numeric-settings sweep passed `tests/run.py paper` (22 tests,
including printing paper modules), `tests/run.py hygiene` (5 tests), and
focused app performance, malformed-settings and PDF/X settings tests. Full
`app` and `pdfx` module runs were interrupted after producing no output for
an extended period; those complete modules have not been verified here.

The prepress image-resolution sweep passed `tests/run.py --one-process pdfx`
(25 tests) and `tests/run.py hygiene` (5 tests). The full application suite
was not run.

The preflight coverage follow-up passed `tests/run.py --one-process pdfx`
(26 tests), `tests/run.py tools_misc` (22 tests) and `tests/run.py hygiene`
(5 tests).

The view-snapshot failure change passed `tests/run.py manage` (31 tests),
`tests/run.py tools_misc` (22 tests), `tests/run.py tools_nup` (30 tests),
and `tests/run.py hygiene` (5 tests). One manager rendering timing assertion
failed when the modules ran concurrently; it passed alone and in the full
manager module when rerun separately.

The view-snapshot revision change passed `tests/run.py manage` (32 tests),
`tests/run.py tools_nup` (30 tests), `tests/run.py export` (24 tests), and
`tests/run.py hygiene` (5 tests). The missing-source regression was also run
individually after being added to the revision test.

The form-field ownership change passed `tests/run.py tools_misc` (23 tests),
`tests/run.py printing_forms` (10 tests) and `tests/run.py hygiene` (5 tests).
The focused ownership test was rerun after adding a source-revision assertion.

The panel job-lifecycle change passed `tests/run.py cancel` (17 tests across
panel and printing cancellation), `tests/run.py tools_misc` (23 tests),
`tests/run.py tools_colour` (41 tests), and `tests/run.py hygiene` (5 tests).

The deleted-panel callback guard passed `tests/run.py cancel` (18 tests),
`tests/run.py tools_misc` (23 tests), and `tests/run.py hygiene` (5 tests).

The cancelled grayscale scan recovery change passed `tests/run.py tools_colour`
(42 tests), `tests/run.py cancel` (18 tests), and `tests/run.py hygiene`
(5 tests).

The colour-inspection snapshot error handling passed `tests/run.py tools_colour`
(43 tests) and `tests/run.py hygiene` (5 tests).

The snapshot-lease change passed 587 tests across all modules except `test_app`,
plus the complete manager module (36 tests) and focused compression and form
regressions added during that run. The app module did not finish within a
45-second diagnostic run; its local-socket tests failed in the sandbox but
both passed when rerun outside it. One manager render-timing assertion failed
under parallel test load and passed in the separate full manager run.

The forwarded-launch cleanup ordering change passed its focused regression,
the actual single-instance forwarding and three-exit shutdown tests outside
the socket-restricted sandbox, and `tests/run.py hygiene` (5 tests).

The grayscale thumbnail snapshot lifetime change passed `tests/run.py render`
(28 tests), `tests/run.py tools_colour` (43 tests), and `tests/run.py hygiene`
(5 tests). The full suite was not run.

The cross-process temporary ownership change passed `tests/run.py temp_ownership`
(3 tests), `tests/run.py manage` (36 tests), two focused app cleanup tests and
`tests/run.py hygiene` (5 tests), all with an isolated temporary directory.

The page-numbering background-job change passed `tests/run.py visible_page`
(9 tests), `tests/run.py tools_misc` (24 tests), `tests/run.py cancel` (18
tests across two modules), and `tests/run.py hygiene` (5 tests).

The form button field change passed `tests/run.py tools_misc` (25 tests),
`tests/run.py printing_forms` (10 tests), `tests/run.py visible_page` (9 tests)
and `tests/run.py hygiene` (5 tests).

The form choice and read-only field change passed `tests/run.py tools_misc`
(27 tests), `tests/run.py printing_forms` (10 tests) and `tests/run.py hygiene`
(5 tests), including checking the saved choice's appearance and export value.

The decrypted-source lifetime change passed `tests/run.py temp_ownership`
(5 tests), `tests/run.py manage` (36 tests), `tests/run.py render` (28 tests)
and `tests/run.py hygiene` (5 tests).

A focused regression also opened the same decrypted file in two tabs and
verified it remains readable until the final tab closes.

After these cross-cutting changes, an isolated-process run of all test modules
except `test_app` passed 600 tests. An earlier broad run reported two failures;
its retained summary did not identify them, and they did not recur in the
subsequent full non-app run. The previously noted full app-module hang remains
unresolved; all 22 app checks passed when run individually in isolated
processes. Four local-socket or real-shutdown checks required access outside
the sandbox and used a private temporary directory.

The prepress font-scan change passed `tests/run.py pdfx` (29 tests),
`tests/run.py printing_forms` (10 tests), `tests/run.py printing_bitmap_warnings`
(2 tests) and `tests/run.py hygiene` (5 tests).

The transparency scan change passed `tests/run.py pdfx` (30 tests),
`tests/run.py tools_misc` (27 tests) and `tests/run.py hygiene` (5 tests).

The Type 3 font follow-up passed the complete PDF/X and hygiene modules; its
regression checks both embedded glyph streams and missing glyph procedures.

The panel cancellation reporting and failed pool-start changes passed
`tests/run.py cancel` (20 tests across the panel and printing modules).

The verification worker response checks passed `tests/run.py verify_pool`
(16 tests) and `tests/run.py hygiene` (5 tests).

The pattern, shading and inline-image colour scan changes passed
`tests/run.py tools_colour` (45 tests).

The ICC installation and malformed-tag changes passed `tests/run.py pdfx`
(33 tests), a focused truncated-header regression and hygiene (5 tests).

The imposition source-index checks passed `tests/run.py tools_nup` (31 tests),
`tests/run.py print_handling printing_imposition hygiene` (47 tests).

Decrypted-source leases for Save As, numbered split and orientation selection
passed `tests/run.py temp_ownership` (7 tests), `tests/run.py export` (24
tests), `tests/run.py manage` (36 tests), and hygiene (5 tests). The manager
module was rerun after adding the orientation lease.

Shared thumbnail leases and sheet-preview metadata leases passed
`tests/run.py render tools_booklet_preview tools_nup hygiene` (69 tests) and
`tests/run.py temp_ownership tools_crop` (49 tests). The new ownership tests
cover actual decrypted input during both kinds of sheet preview work.

Print source leases passed `tests/run.py temp_ownership printing_cancel
printing_imposition_preview hygiene` (29 tests), followed by an expanded
`tests/run.py temp_ownership` (12 tests), including preview geometry and
rendering and cancellation while print preparation is running.

The ICC catalog correction passed `tests/run.py pdfx tools_colour` (79 tests).

Decryption now writes through the original private temporary-file descriptor,
avoiding a pathname replacement followed by a best-effort permission change.
It passed `tests/run.py temp_ownership` (13 tests) and two focused app tests
for private unlocked copies and password handling, using a private TMPDIR.

Unlocking now reports an I/O or parsing failure as an open error instead of
calling it an incorrect password, and a newly decrypted copy is retired when
the tab cannot be constructed. `tests/run.py temp_ownership hygiene` passed
20 tests; the existing password-handling app regression also passed with a
private TMPDIR.

Single-instance forwarding now resolves relative paths before sending them,
rejects filenames that the line protocol cannot represent, and detects failed
or incomplete socket writes. `tests/run.py instance hygiene` passed 8 tests;
the actual two-process forwarding regression passed outside the sandbox with
a private socket key and TMPDIR. This is still not an acknowledged handoff:
a truncated multi-file request ending after an earlier newline can be mistaken
for a complete shorter request, so fallback may open those earlier files twice.
An incompatible framing change also needs a transition for older instances.

A broad isolated-module run excluding `test_app` passed 626 tests and exposed
one ICC installer regression: rejecting a non-CMYK profile first tried to
create a file in a read-only profile directory. The input is now checked before
staging and the staged bytes are still checked again. The full PDF/X module
passed 35 tests after the correction, including a new read-only-path test.
The subsequent isolated-module rerun on the corrected code passed 628 tests
across all modules except `test_app`. The known full app-module hang remains;
the changed password and single-instance paths were tested individually.

The next viewer pass traced text-edit subprocesses, page-box reads and the
single-page colour scans. These workers now lease decrypted sources until
their worker cleanup, including cancellation and submission failure. Colour
scan completion callbacks are connected before submission so a fast job cannot
finish before its slot is registered. A failed page-box read clears its request
key so a subsequent request can retry. `tests/run.py text_edit tools_crop
hygiene` passed 55 tests, including a blocked text worker using a real unlocked
PDF and a failed page-box read followed by a successful retry. Viewer render
queue tasks and other readers still need their own lifetime audit.

The shared page writer now rejects stale source-page indices by default.
Previously it could silently omit an invalid page during Ctrl+S, a flattened
tool view or a page-selection move. Save, snapshot and move explicitly require
every page before writing or publishing; export and text editing retain their
existing shortened-result handling. A manager regression covers all three
paths and verifies the original bytes and selection survive. A source that
changes while retaining valid page indices is a separate unresolved problem.
`tests/run.py manage export text_edit pagebox_rules hygiene` passed 78 tests.
Because the writer is shared across the application, the isolated-module suite
was also rerun with a private temporary directory: 631 tests passed across all
modules except `test_app`, whose known full-module hang remains unresolved.

The next render-cache pass found that replacing a PDF with another file of the
same size and modification time could retain the old parsed document and screen
image. Revision keys now include device, inode and change time. The document
cache checks the revision after parsing, discards a parse of a changed file,
and retries at most three times; it also finds revisions installed by other
threads during the parse. New tests exercise timestamp-preserving replacement,
replacement during open and repeated changes, including closing discarded PDFium
documents. `tests/run.py render viewer_zoom tools_colour tools_booklet_preview
tools_nup hygiene` passed 134 tests. Revision metadata is not a content hash;
the 100 ms screen-cache TTL and changes during rendering remain limitations.

A physical-print pass found that local custom paper names were passed directly
to CUPS even though the queue may not recognize those names. The spool path
now sends the selected dimensions in points, normalized to the same feed axes
as the prepared sheet; encoded queue `Custom.…` keys keep their own dimensions.
The regression inspects actual `lp` options for portrait and landscape entries
and a conflicting local name. `tests/run.py printing_paper printing_orientation
printing_spool paper hygiene` passed 56 tests, and the final narrowed rerun
passed 27. No physical printer was available for validation.

PDFium page-cache retirement held only weak document-to-page references: dropping
the cache's last page wrapper while holding the registry and page locks could
run a PDFium finalizer without PDFIUM_LOCK. Retired handles now retain those
wrappers until their final user checks in; the document and wrappers are closed
and released under PDFIUM_LOCK without either registry lock. Shutdown no longer
clears pages belonging to still-active retired handles. Regressions check the
locks held when a finalizer runs and confirm a real cached PDFium page closes.
`tests/run.py render hygiene` passed 38 tests. This fixes this cache-owned
finalization path, not the separate process-wide cyclic-GC problem below.

Colour-space page and stream caches are shared by concurrent viewer and tool
workers. Their oldest-entry eviction previously selected and removed a key in
separate unsynchronized steps; a competing eviction could interrupt a scan.
Cache reads and bounded writes now use one short lock, without holding it during
PDF parsing or content inspection. A concurrent regression widens the eviction
race and checks that all scans complete and the cache stays bounded.
`tests/run.py tools_colour pdfx hygiene` passed 86 tests.

A later isolated-module run excluding `test_app` passed 638 tests, including
the PDFium retirement and colour-cache regressions. The immediately preceding
wide run reported 598 passed, one failed test and one crashed module, but its
temporary log was deleted before the failures could be identified. Their cause
is unknown; the clean rerun does not establish that the earlier crash was the
known intermittent native fault. The known full `test_app` hang remains open.

Rough-crop sources previously had no process owner and remained in the temp
directory after normal exit. They now share a private TemporaryDirectory that
outlives tabs and undo histories. A subprocess regression checks file and
directory permissions and normal-exit cleanup. `tests/run.py crop_draw manage
text_edit hygiene` passed 58 tests. Abnormal termination and older crop files
still need a conservative orphan-cleanup design.

Decrypted copies and flattened page-manager views used predictable shared temp
directories without checking the directory owner or permissions. Both now use
per-user stores on POSIX, created with mode 0700, and a common check rejects
symlinks, foreign owners and directories accessible to other users before
writing or sweeping. `tests/run.py temp_ownership manage hygiene` and two
focused app startup/unlock tests passed 60 tests. Old `folio_unlocked` and
`folio_view` directories are no longer swept by new versions: they can contain
customer PDFs, including tagged files, and need manual cleanup after all older
instances have closed. Non-POSIX access-control semantics are not validated by
the POSIX mode check. This does not address other temporary-document paths.

Parallel Ghostscript output is now checked against each assigned page range
before merging, so a short chunk and an oversized chunk cannot cancel each
other out in a later total-page-count check. A regression verifies the merge
rejects 7 and 9 pages for two 8-page ranges and preserves existing output.
`tests/run.py gs_pool tools_colour pdfx hygiene` passed 103 tests; the focused
regression and hygiene passed again after adding translated errors. This check
does not prove the content of an individual page is correct.

The shared subprocess batch runner now aborts and joins workers already
started if starting a later thread raises, allowing their subprocesses to be
terminated and reaped before the error reaches the caller. A regression starts
a real sleeping child, forces the next thread start to fail and checks the
first worker has exited. `tests/run.py gs_pool cancel temp_ownership hygiene`
passed 60 tests, including the print-cancellation module selected by `cancel`.
This does not resolve the bounded application-shutdown wait noted below.

A later isolated-module suite passed 642 tests across all modules except the
known-hanging full `test_app` module. A subsequent focused run of
`merge_preview` crashed with a traceback from a deferred focus callback
accessing a deleted tab bar. The callback now checks the viewer, tab bar and
target widgets for Qt deletion before use; a regression invokes it after the
viewer is destroyed. `tests/run.py input_formats merge_preview hygiene`
then passed 48 tests. The traceback identifies a real teardown failure but
does not conclusively establish the cause of the native crash.

Batch input conversion now raises cancellation between files and after the
last conversion instead of returning a shortened list as a completed batch.
The focused input-format run covers cancellation at both points. This preserves
the result's one-entry-per-input contract; other conversion edge cases remain
outside this pass.

Temporary-source lease bookkeeping now lives in `tools/source_lifetime.py`
instead of the panel widget base. One shared render-task mixin applies it to
viewer thumbnails, full pages and regions, plus detailed output-sheet windows;
panel thumbnails use the same implementation. Tasks keep decrypted copies and
managed snapshots until they finish or are discarded by the queue, while
missing ordinary sources still reach the renderers' existing error paths. A
regression exercises all four task types with a real decrypted PDF, including
discard and repeated cleanup. `tests/run.py temp_ownership render manage
viewer_zoom tools_booklet_preview tools_nup hygiene` passed 145 tests. Two
earlier runs failed the manager-switch timing assertion because unrelated
pre-render requests appeared in the shared queue mock; the isolated assertion
and a later full module passed. Other asynchronous readers still need auditing,
and source leases do not freeze ordinary files against external modification.

Decrypted copies and retired view snapshots now remain tracked when deletion
fails, so shutdown retries transient failures instead of forgetting sensitive
files that still exist. A regression simulates denied deletion, then verifies
both kinds are removed on retry. Failures after the final shutdown attempt can
still leave files for a later startup sweep; persistent OS errors cannot be
repaired by the application.

A hidden single-page view could also submit speculative renders when an old
timer fired. It now skips that work and resets its aim so showing the view can
schedule fresh work. A regression checks the hidden-view path. `tests/run.py
temp_ownership manage render hygiene` passed 94 tests after this change, and
`tests/run.py viewer_zoom` passed 17. One previous combined run still hit the
manager-switch queue assertion; the passing rerun does not prove all timing
interference is eliminated.

Render-queue cancellation now removes pending tasks under the queue lock and
performs their cancellation and lease cleanup after releasing it. Cleanup may
delete temporary files, so it must not block other queue operations or re-enter
the queue under its own lock. Tasks rejected after shutdown are also marked
cancelled. A regression checks the lock in cleanup for cancellation, shutdown
and rejected submissions; `tests/run.py render temp_ownership viewer_zoom
hygiene` passed 75 tests. The queue's bounded shutdown wait remains a separate
unresolved lifetime issue.

After the shared ownership and queue changes, the isolated-module suite passed
648 tests across every module except the known-hanging full `test_app` module.
This does not replace physical-printer testing or close the intermittent native
crash and other lifetime investigations documented above and below.

The paper settings and queue enumeration pass found two namespace collisions.
New shop sizes cannot use the `Custom.` prefix reserved for CUPS dimension
keys; old entries remain visible and removable, but must be renamed to print
reliably. Validation messages now use the translation layer. A queue-reported
stock with the same name as a shop size now keeps the queue's measured
dimensions instead of inheriting the shop dimensions. `tests/run.py paper
printing_paper hygiene` passed 30 tests. Physical queue behavior and legacy
reserved-name migration still need verification.

The shared subprocess watcher now stops and reaps a child when communication
raises an unexpected exception as well as on timeout or cancellation. A test
uses a real child and simulates a communication failure. `tests/run.py cancel
gs_pool hygiene` passed 45 tests. This does not resolve bounded shutdown or
subprocess descendants outside the direct child's ownership.

The export publication boundary now rejects mismatched lists and repeated
destination paths before replacing anything; otherwise `zip` could publish a
partial job, or a duplicate path could overwrite a previously published page.
Split-PDF writers are also closed on success and failure, as the shared export
snapshot writer already was. `tests/run.py export hygiene` passed 30 tests,
including new checks that invalid publication preserves existing outputs and
staged files. This is a boundary check, not an audit of every converter or of
the cancellation/publication race documented below.

Incomplete flattened views and decrypted files now enter the same retry
bookkeeping as completed temporary files if their first deletion fails. Tests
force a failed write or unlock and a denied removal, then verify shutdown
removes the tracked partial file. `tests/run.py temp_ownership manage hygiene`
passed 62 tests. A persistent deletion error can still leave private temporary
files until a later sweep, as noted above.

The full-page render cache now accounts for the Python character boxes it
retains alongside each image. Previously dense text could consume significant
memory without counting against the cache budget. Shared or interned strings
can make the estimate conservative, and the cache intentionally retains one
oversized entry for the current page. `tests/run.py render viewer_zoom hygiene`
passed 58 tests. Other retained objects and the end-to-end file revision race
remain outside this focused accounting change.

The separate unscaled text-geometry cache in `render/region.py` was bounded by
32 pages rather than bytes. It now shares the character-size estimate and has
a 32 MiB budget as well as the existing entry limit. An oversized page is not
retained, so repeatedly requesting its text can require re-extraction. A test
covers byte eviction and that oversized case; `tests/run.py render viewer_zoom
hygiene` passed 59 tests. This budget is separate from the page-image slider.

After the paper, subprocess, export, temporary-file and render-cache changes,
the isolated-module suite passed 656 tests across all modules except the
known-hanging full `test_app` module. The exclusions and physical-printer and
native-crash limitations recorded above still apply.

The OCR fallback now treats an unreadable existing-text check as a failure
instead of assuming the page is an image and rasterizing it. PDFium page and
text handles and the fallback PDF writer are closed explicitly. Each Tesseract
result must contain exactly one page before it can enter the output, preventing
incorrect per-page results from cancelling out in the final page-count check.
Regressions preserve an existing destination when the text check fails or an
OCR result has multiple pages. `tests/run.py tools_misc hygiene` passed 34
tests; `tests/run.py tools_misc cancel` passed 51 after writer cleanup. OCR
accuracy and other backend-specific behavior remain outside this pass.

The shared page/file grid shortcut filter now uses a single mapping for Qt's
shortcut override and key execution. Multiline text editors retain their own
editing keys, and combinations with unrelated modifiers no longer trigger grid
actions. `tests/run.py merge_preview manage hygiene` passed 73 tests, including
the existing keyboard integration and new editor/modifier cases. Other global
shortcut interactions and the clipboard snapshot issue below still need review.

Page numbering now closes its source and stamp readers and its writer on all
paths, and passes cancellation into view assembly. A cancellation regression
exposed that this version of `pypdf` does not close a `PdfWriter` on context
manager exit; the OCR writer added in the preceding pass and the text-edit
child's writer now use explicit `closing()` as well. The first version of the
numbering cleanup test failed before that correction. `tests/run.py
visible_page tools_misc text_edit shell_preferences hygiene` passed 57 tests
afterward. The numbering publication race and ordinary-source revision risks
remain as previously recorded.

The queued select-all callback for numeric fields now checks whether Qt has
deleted the widget before using it. A destroyed-widget regression passed in
the shell-preferences module in the same 57-test run. This does not constitute
a complete audit of deferred callbacks throughout the shell.

Plugin replacement now copies into a temporary directory on the destination
filesystem and only replaces the installed file after the copy succeeds;
dangling destination symlinks also trigger the replacement confirmation.
`tests/run.py tools_misc hygiene` passed 36 tests, including failed-copy and
symlink cases. A subsequent lifecycle pass separated directory listing from
plugin loading: manager refresh and installation now display filenames without
executing modules; startup discovery still imports them. Dynamic plugin names
and descriptions are no longer displayed in the manager before startup.
The form-field loader and PDF encryption probe also close their pypdf readers
deterministically. `tests/run.py tools_misc temp_ownership hygiene` passed 56
tests, and the isolated restricted/locked PDF app test passed separately.

Quick-crop now closes its PDF writer on both invalid selections and successful
writes. The file-merge path now appends whole source documents rather than
copying individual pages, retaining their AcroForm fields. Two source documents
with the same field name are rejected with an actionable message: pypdf's
otherwise-ambiguous duplicate fields can no longer be addressed independently.
An integration test covers values from two distinct forms, and another checks
that conflicting names leave the merge tab and source files in place.
`tests/run.py merge_preview crop_draw manage hygiene` passed 82 tests. Merging
still runs its final PDF assembly on the GUI thread, and complex form types and
cross-document links have not been comprehensively audited.

View snapshots, page-manager saves and selection copies now close their
`PdfWriter` on success or failure; blank-page insertion also closes its source
reader and writer. The existing snapshot write-failure regression now checks
writer cleanup as well. `tests/run.py manage merge_preview crop_draw export
hygiene` passed 107 tests. Other PDF-writing paths, including forms and print
subsets, still need their own lifetime audit.

Form filling now holds its source reader and output writer in explicit scopes,
and rejects an empty field set before opening or copying the PDF. The print
subset writer is closed on cancellation and other exits, alongside its source
readers. Cancellation tests check both closures. `tests/run.py tools_misc
printing_spool printing_forms printing_imposition hygiene` passed 88 tests.
This focused ownership pass does not establish print-output correctness for
all printers or uncommon form structures.

After the OCR, shortcut, writer-ownership, plugin and merge changes, the
isolated-module suite passed 667 tests across all modules except the
known-hanging full `test_app` module. This does not resolve the page-manager
form-name collision below, the native-crash investigation, or the need for
physical-printer testing.

The shared page-view writer now checks field trees reached by selected page
widgets before adding pages. It rejects cross-document duplicate field names
with an actionable message, instead of writing a catalog with ambiguous
values. It follows hierarchical parents and siblings, because pypdf can clone
an entire field tree from one widget, and reuses a reader for path aliases.
Unrelated field trees on unselected pages do not block a selection. This is a
guard, not automatic field renaming: the operator must rename or flatten
conflicting fields. Tests for page management, export, text edits, pagebox
rules and hygiene passed (82). Unusual malformed forms and form scripts still
need broader interoperability testing.

A further print-path reproduction combined two different PDFs with a field
named `customer` containing ALPHA and OMEGA. After print preparation, both
pages contained ALPHA. The print subset now uses the same collision check and
stops before writing the subset; the check covers both ordinary hierarchical
names and pypdf's `/TM` mapping names. It also recognizes a content-edited
page as belonging to its original source. Selected widget trees can include
siblings on unselected pages, so the guard conservatively rejects a collision
in those cloned trees. Each reachable tree is now scanned once per operation
while its reader stays open, and later widgets are checked against the cached
membership; this avoids repeatedly walking a large shared tree. The affected
manager, print, export and hygiene modules passed 103 tests. Uncommon form
structures and scripts still need interoperability testing. Whole-file merge
now also checks underlying names as well as `get_fields()` mapping names: two
fields with the same `/T` and different `/TM` values previously bypassed its
guard. Merge-preview and hygiene tests passed 37 tests.

Temporary allocation in PDF/X, grayscale, imposition and both vector print
paths is now inside cleanup scopes. A failed second allocation no longer
leaves the first file behind; grayscale also cleans its batch input if batch
allocation fails. Failure-injection tests cover these paths. The relevant
sidebar, imposition, PDF/X and hygiene modules passed 150 tests, and printing,
page-manager and hygiene modules passed 99 tests before the additional `/TM`
check; targeted tests for that check passed afterwards. These are isolated
module checks, not physical-printer verification.

## PDF/X and merge view pass — 2026-12-25

Systematically read `tools/panels/pdfx.py` and `tools/viewer/merge.py`,
including PDF/X passthrough, staging, Ghostscript parameters, box and output
checks, file-card rendering, selection, drag/drop, clipboard and undo. Traced
the prepress transparency scanner, ICC helpers, shared render queue and merge
controller as dependencies; the controller was not re-reviewed in full.

PDF/X output-intent checking now verifies the intent subtype and the embedded
ICC header and declared byte length instead of trusting `/N` alone. X-3 checks
transparency across all pages, while advisory preflight retains its 200-page
limit. Its raster budget now accounts for `/UserUnit` and rejects sheets that
cannot fit even at the supported minimum resolution. In the merge view,
boundary moves and no-op or invalid drops no longer clear redo; file-card drops
must originate in their own grid, and the selected-file PDF reader is closed.

The PDF/X, prepress-image and hygiene modules passed 52 tests; merge-preview
and hygiene passed 41; colour, visible-page and hygiene passed 66. The first
PDF/X run found a pre-existing font-test
fixture with a fake ICC profile, which was replaced with a real profile before
the complete rerun. Limits: these PDF/X checks are structural, not independent
PDF/X certification. Transparency traversal can conservatively flag unused
resources and does not cover every annotation appearance. If X-3 input has
any disabled layer, the existing conversion skips the rendered page-integrity
comparison for the entire document; design a per-page verification strategy
that respects layer visibility. A named output condition is compared by its
identifier, not full profile identity. The merge view still builds all file
cards and reads selected PDF metadata on the GUI thread; large inputs may
stall it. Its clipboard stores paths, so later replacement of a source can
change pasted content. The inventory records 65 reviewed of 94 application
files, not risk coverage.

## Forms, booklet and window controls pass — 2026-12-25

Systematically read `tools/panels/forms.py`, `tools/panels/impose.py`,
`tools/shell/titlebar.py` and `tools/viewer/document_tabs.py`, including form
field loading and staged publication, booklet preview and export ownership,
menu actions, tab ordering, close and drop-preview behavior. Traced their
shared writer, print-content, view-snapshot and lifetime interactions where
needed; those surrounding modules were not re-reviewed in full.

QPDF can leave a widget with no usable appearance after flattening. Forms now
rejects remaining widgets before publication, rather than relying solely on a
whole-page ink count that could be satisfied by another field. The booklet
tool captures UI settings on the GUI thread but performs its page-tree
geometry read, sheet validation and imposition setup in the owned job. The
title bar now anchors a maximized-window drag to the window's monitor position
and accepts an origin at (0, 0). Preflight was revisited to stop calling a
file print-ready merely because the chosen subset of checks passed; with no
applicable checks it now says so instead of reporting a pass.

Forms, print-form and hygiene tests passed 55; booklet preview, N-up,
temporary ownership and hygiene tests passed 62; tab/drop, shell preferences
and hygiene tests passed 43. The preflight, colour and hygiene run passed 66;
the final preflight, shell preferences and hygiene run passed 21. Limitations:
a successful flatten still depends on
the underlying renderer and coarse ink comparison to detect a widget removed
without drawing its value. Some non-widget annotations can remain interactive;
signature validity and uncommon field types need further interoperability
testing. `require_pdf()` and snapshot construction can still do synchronous
work before booklet submission, and cancellation cannot interrupt a single
page-tree parse. Sampled preflight colour detection is not a conformance test.
The inventory now records 63 reviewed of 94 application files, not risk
coverage.

## Text editing, plugins and preflight pass — 2026-12-25

Systematically read `tools/pdf_text.py`, `tools/viewer/text_editor.py`,
`tools/plugin_manager.py` and `tools/panels/preflight.py`, tracing text
selection, styled drafts, subprocess ownership and PDF publication; plugin
discovery and staged installation; and preflight checks and worker resources.
The associated tests and `single_page.py` job callbacks were examined for
these interactions; the latter was not reviewed as a whole.

Text replacement used the first span's opacity for every replacement run.
It now rejects replacements containing multiple non-space opacities, and uses
the retained run's opacity when only one remains. Empty replacement still
removes the selected text. Plugin refresh clears details for the previous
selection. Preflight now compares physical page size using `/UserUnit`, closes
its pypdf reader, and only opens PDFium when colour rendering is selected.
The text-edit, miscellaneous-panel and hygiene modules passed 53 tests;
the final visible-page, colour and hygiene run passed 65 tests. PDF/X and
preflight integration tests also passed before the final renderer-opening
refactor (40 PDF/X tests).

Limits: shaped text, font substitution, transparency and complex PDF graphics
cannot be exhaustively verified by these tests; mixed-opacity replacements are
intentionally refused. Preflight's raster colour detection remains a sampled
heuristic; the subsequent pass above corrected its general pass wording. Its
process-wide GC coordination remains the
known cross-worker issue below. `/UserUnit` handling elsewhere in the viewer,
printing and export still needs a separate end-to-end audit. Plugin modules
execute arbitrary code at startup by design; this pass did not attempt plugin
isolation. The inventory count is 59 reviewed of 94 application files, not a
measure of risk coverage.

## Follow-up findings from the page-manager pass

- The shared page clipboard is stable across saves since 176e43c. Copied
  decrypted sources are still retained until process exit rather than released
  when the clipboard and all histories let them go.
- Grayscale, preflight, forms and verification independently disable and enable
  process-wide cyclic GC, including nested and overlapping calls. Some collect
  outside the PDFium lock. Audit coordinated GC ownership and finalizers with
  the documented PDFium/registry lock-order rule before changing it; one
  nested call can currently re-enable GC while an outer one still needs it off.
  `PdfBitmap.to_pil()` may share the bitmap buffer; simply collecting under
  PDFIUM_LOCK can run unrelated finalizers that acquire other locks, so a
  complete fix needs explicit bitmap ownership and lock-order analysis.
- Ordinary source files can still change after a job starts. Legacy untagged
  temporary files are deliberately retained, including decrypted copies;
  see the shell entry above.
- Shutdown waits for the render queue and Qt's worker pool only up to their
  configured timeouts, then continues with widget teardown. A worker blocked
  beyond that limit can therefore still be running. Resolve shutdown
  ownership and late signal delivery without making a hung external program
  leave the application permanently uncloseable.
- Retargeting a tab after a full PDF Save As can leave its former decrypted
  source registered until shutdown. Retiring it immediately needs to account
  for other tabs, copied pages, render tasks and print/preview readers, some
  of which do not yet lease their inputs. Audit those readers before changing
  the lifetime; do not trade a retained file for missing pages in a live job.

## Outstanding work

Every application file has had one systematic pass. What remains is outside
that list, or needs equipment or a decision:

1. **Physical printing:** both delivery paths, trays, duplex, margins, scaling
   and marks on each press. Nothing in this review was printed.
2. **Packaging and installation:** install.sh, uninstall.sh, pyproject.toml and
   requirements.txt, on a clean machine, including upgrades and missing
   external programs.
3. **UserUnit:** an end-to-end audit through viewer, printing and export.
4. **Shutdown and GC ownership:** the two follow-up findings above.
5. **Desktop checks:** real drags between tabs, activation under the compositor
   in use, touchpad scrolling, and memory over a long day.
6. **Operator decision:** whether closing a tab with changed pages should ask,
   as it does now, for temporary documents that were only turned and printed.
