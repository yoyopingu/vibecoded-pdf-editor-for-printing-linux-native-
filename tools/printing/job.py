"""
One print job, from the settings that were chosen to the handoff.

The dialog captures a PrintRequest on the GUI thread; PrintJob carries it out
on a worker: impose if asked, then write the PDF, spool through Ghostscript and
lp, or rasterise. Nothing here touches a widget. Only Qt's own printing has to
run on the GUI thread, so that one step travels back as a QtHandoff.
"""
import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, field, replace
from typing import Optional

from tools.ghostscript import unlink
from tools.i18n import tr
from tools.jobs import Cancelled, Progress
from tools.printing.content import DOCUMENT, PrintContentError, prepare_print_pdf
from tools.printing.handling import (
    FIT, FIXED, build_booklet_pdf, build_nup_pdf, build_poster_pdf,
    poster_label_prefix, poster_sheet_sizes, sheet_size)
from tools.printing import spool
from tools.printing.spool import paper_size_pt, prerender_for_qt, print_via_gs
from tools.viewer.model import PageModel


class JobReporter:
    """Progress out, cancellation in, and the point after which it is too late."""

    def __init__(self, job=None, emit=None):
        self._job = job
        self._emit = emit
        self._lock = threading.Lock()
        self._handoff = False
        self._cancelled = False

    def bind(self, job, emit):
        """The popup can cancel even before the pool starts this job."""
        with self._lock:
            self._job = job
            self._emit = emit
            if self._cancelled:
                job.cancel()

    def __call__(self, message):
        self._emit(message)

    @property
    def cancelled(self):
        return self._cancelled or (self._job is not None and self._job.cancelled)

    @property
    def handoff_started(self):
        with self._lock:
            return self._handoff

    def check(self):
        if self.cancelled:
            raise Cancelled()

    def begin_handoff(self):
        with self._lock:
            self.check()
            self._handoff = True

    def cancel(self):
        with self._lock:
            if self._handoff:
                return False
            self._cancelled = True
            if self._job is not None:
                self._job.cancel()
            return True


@dataclass(frozen=True)
class PrintRequest:
    """Everything the operator chose, read off the widgets once."""
    pdf_path: str
    model: PageModel
    pages: list
    printer_name: str
    copies: int
    collate: bool
    duplex: bool
    duplex_edge: str
    color_mode: str
    paper_source: Optional[tuple]    # (keyword, tray), None = printer default
    paper_key: str
    orient_idx: int
    scale_idx: int
    scale_pct: int
    comments_forms: str
    handling: str
    handling_opts: dict
    as_bitmap: bool
    raster_dpi: int
    hw_margin_mm: float
    save_pdf: Optional[str] = None   # destination of "In PDF drucken"

    @property
    def imposed(self):
        return self.handling in ("poster", "nup", "booklet")

    def source_paths(self):
        return tuple(self.model.page_source(self.model.order[pos], self.pdf_path)[0]
                     for pos in self.pages)


@dataclass(frozen=True)
class JobSource:
    """The document as it leaves imposition: the operator's file, or sheets."""
    path: str
    model: PageModel
    pages: list
    scale_idx: int
    scale_pct: int
    orient_idx: int
    comments_forms: str
    sheets: bool = False
    # Pages an imposed job could not read. They never reach a sheet, and the
    # result counts sheets, so they are named beside it instead.
    dropped: list = field(default_factory=list)


@dataclass(frozen=True)
class QtHandoff:
    """Staged page images for the GUI thread to draw. Set `done` when finished
    with them, whatever the outcome: the worker deletes the files after it."""
    request: PrintRequest
    source: JobSource
    rendered: list
    skipped: list
    reporter: JobReporter
    done: threading.Event


def stage_raster_page(item, work):
    """Swap a page's pixels for a file holding them, registered in `work`."""
    fd, path = tempfile.mkstemp(suffix="_print_page.png")
    os.close(fd)
    try:
        item.image.save(path, "PNG", compress_level=1)
    except Exception:
        unlink(path)
        raise
    work.append(path)
    return item._replace(image=path)


class PrintJob:
    """Runs one PrintRequest on a worker.

    Results leave through job.emit_data as (kind, args): "status" (message),
    "finished" (pages, copies, skipped, dropped), "failed" (message) and "qt"
    (QtHandoff). `receiver_gone` says whether the dialog still exists; during
    shutdown nothing else would end the wait for Qt to draw.
    """

    def __init__(self, request, reporter, receiver_gone=lambda: False):
        self.request = request
        self.reporter = reporter
        self._receiver_gone = receiver_gone
        self._job = None
        self._errors = []
        self._sheets = False     # page progress counts sheets once imposed

    def __call__(self, job):
        self._job = job
        self.reporter.bind(job, self._status)
        try:
            # Gone before the sheets are, never the other way round: every
            # output path reads them until it returns.
            with tempfile.TemporaryDirectory(prefix="folio-print-") as folder:
                self.reporter.check()
                source = self._impose(folder) if self.request.imposed else self._whole_file()
                self.reporter.check()
                self._output(source)
        except Cancelled:
            raise
        except Exception as exc:
            logging.exception("print preparation failed")
            if self.reporter.handoff_started and not self.request.save_pdf:
                self._failed(tr(
                    "Druckfehler: Die Übergabe an den Drucker "
                    "ist nicht bestätigt. Bitte die Druckerwarteschlange "
                    "prüfen, bevor der Auftrag erneut gesendet wird.\n") + str(exc))
            else:
                self._failed(tr("Druckfehler:") + "\n" + "\n".join(
                    [*self._errors, str(exc)]))

    # ── What goes back to the dialog ─────────────────────────────────────────

    def _status(self, message):
        self._job.emit_data(("status", (message,)))

    def _page_status(self, update):
        self._status(replace(update, sheet=self._sheets or update.sheet))

    def _failed(self, message):
        self._job.emit_data(("failed", (message,)))

    def _finished(self, source, skipped):
        self._job.emit_data(("finished", (
            source.pages, self.request.copies, skipped, source.dropped)))

    # ── What is printed ──────────────────────────────────────────────────────

    def _whole_file(self):
        r = self.request
        known = paper_size_pt(r.paper_key) is not None
        return JobSource(r.pdf_path, r.model, r.pages, r.scale_idx, r.scale_pct,
                         r.orient_idx if known else 0, r.comments_forms)

    def _impose(self, folder):
        """Subset and Comments & Forms first, then the poster, n-up or booklet."""
        from pypdf import PdfReader
        from tools.pagebox import displayed_size

        r, opts = self.request, self.request.handling_opts
        subset, prepared, imposed = (
            os.path.join(folder, name)
            for name in ("subset.pdf", "prepared.pdf", "sheets.pdf"))
        dropped = spool.write_subset_pdf(
            r.pdf_path, r.model, r.pages, subset,
            page_progress=self._page_status, progress=self.reporter)
        prepare_print_pdf(subset, prepared, r.comments_forms, progress=self.reporter)
        self.reporter.check()

        with PdfReader(prepared, strict=False) as reader:
            sizes = [displayed_size(page) for page in reader.pages]
        paper = paper_size_pt(r.paper_key)
        physical = not r.save_pdf
        self._status(tr("Druckbögen werden aufgebaut…"))
        if r.handling == "poster":
            sheets = poster_sheet_sizes(
                paper, r.orient_idx, sizes, physical=physical,
                tile_pct=opts["tile_pct"], overlap_mm=opts["overlap_mm"])
            labels = None
            if opts["labels"]:
                labels = [poster_label_prefix(r.model, pos, r.pdf_path)
                          for pos in r.pages if pos + 1 not in dropped]
            count = build_poster_pdf(
                prepared, None, paper, opts["tile_pct"], opts["overlap_mm"],
                opts["cut_marks"], opts["labels"], imposed,
                label_name=os.path.basename(r.pdf_path), page_labels=labels,
                page_paper_pts=sheets, progress=self.reporter)
            # The imposed file owns its geometry. A mixed-size poster can have
            # landscape and portrait tiles, and then has no single orientation.
            sheet = sheets[0] if len(set(sheets)) == 1 else None
            message = tr("Poster: {n} Kachel(n)…")
        else:
            sheet = sheet_size(paper, r.orient_idx, sizes, r.handling, physical=physical)
            if r.handling == "nup":
                count = build_nup_pdf(
                    prepared, None, sheet, opts["count"], opts["order"],
                    opts["border"], opts["nup_rotate"], imposed, progress=self.reporter)
                message = tr("Mehrere: {n} Bogen…")
            else:
                count = build_booklet_pdf(
                    prepared, None, sheet, opts["bind"], opts["side"],
                    opts["sheet_from"], opts["sheet_to"], opts["booklet_rotate"],
                    imposed, progress=self.reporter)
                message = tr("Broschüre: {n} Bogen…")
        self._status(message.format(n=count))
        self._sheets = True
        return JobSource(
            imposed, PageModel(count), list(range(count)),
            # The page is already the sheet. A physical poster is the one that
            # is fitted once more, to the printer's printable area.
            FIT if r.handling == "poster" and physical else FIXED, 100,
            0 if sheet is None else 2 if sheet[0] > sheet[1] else 1,
            # The sheets already contain the selected print content. Applying
            # "fields only" again erases it all.
            DOCUMENT, sheets=True, dropped=dropped)

    # ── Where it goes ────────────────────────────────────────────────────────

    def _output(self, source):
        r = self.request
        if r.save_pdf and not r.as_bitmap:
            self._status(tr("PDF wird geschrieben…"))
            self._finished(source, spool.build_print_pdf(
                source.path, source.model, source.pages, r.save_pdf,
                color_mode=r.color_mode, scale_idx=source.scale_idx,
                scale_pct=source.scale_pct, paper_key=r.paper_key,
                orient_idx=source.orient_idx, comments_forms=source.comments_forms,
                report=self.reporter, page_progress=self._page_status))
            return
        # Skipped entirely for "Als Bitmap": Ghostscript re-interprets the PDF
        # and resolves its fonts a second time, which is the one thing this
        # option exists to avoid. Going through it and rasterising afterwards
        # would print the substitution, not the preview.
        if (not r.save_pdf and not r.as_bitmap and shutil.which("lp")
                and self._sent_as_vector(source)):
            return
        self._output_raster(source)

    def _sent_as_vector(self, source):
        """Ghostscript + lp. False when Qt may try instead."""
        r = self.request
        try:
            skipped = print_via_gs(
                source.path, source.model, source.pages, r.copies, r.color_mode,
                r.collate, r.duplex, r.duplex_edge, r.printer_name,
                source.scale_idx, r.paper_key, source.orient_idx, self.reporter,
                paper_source=r.paper_source, scale_pct=source.scale_pct,
                comments_forms=source.comments_forms, hw_margin_mm=r.hw_margin_mm,
                page_progress=self._page_status)
        except (Cancelled, PrintContentError):
            raise  # Retrying with Qt would use the same print preparation.
        except Exception as exc:
            self.reporter.check()
            if self.reporter.handoff_started:
                raise      # lp may have the job: a retry could print it twice
            self._errors.append(f"GS/lp: {exc}")
            logging.warning("vector print path failed; trying Qt", exc_info=True)
            self._status(tr("GS-Pfad fehlgeschlagen — Versuche Qt-Fallback…"))
            return False
        self._finished(source, skipped)
        return True

    def _output_raster(self, source):
        """Page images, for a file, for a CUPS tray, or for Qt to draw."""
        r = self.request
        cups = not r.save_pdf and r.paper_source is not None
        if cups and not shutil.which("lp"):
            raise RuntimeError(tr(
                "Der gewählte Papierschacht benötigt den CUPS-Druckpfad (lp)."))
        work = []
        try:
            # Every destination stages a page at a time, so a long document
            # does not sit in memory as pixels.
            staged = []
            _, skipped = prerender_for_qt(
                source.path, source.model, source.pages, r.color_mode,
                source.scale_idx, source.orient_idx, r.paper_key, r.raster_dpi,
                r.hw_margin_mm, self.reporter, scale_pct=source.scale_pct,
                comments_forms=source.comments_forms, physical=not r.save_pdf,
                page_progress=self._page_status,
                on_page=lambda item: staged.append(stage_raster_page(item, work)))
            kept = [p for p in source.pages if p + 1 not in skipped]
            if r.save_pdf:
                spool.write_raster_pdf(
                    staged, r.save_pdf, r.raster_dpi, pages=kept,
                    page_progress=self._page_status, report=self.reporter)
            elif cups:
                self._submit_raster(source, staged, kept, work)
            else:
                self._draw_with_qt(source, staged, skipped)
                return          # the GUI thread reports how that ended
            self._finished(source, skipped)
        finally:
            unlink(*work)

    def _submit_raster(self, source, staged, kept, work):
        r = self.request
        fd, path = tempfile.mkstemp(suffix="_cups_bitmap.pdf")
        work.append(path)
        os.close(fd)
        sheet = paper_size_pt(r.paper_key)
        # While writing this temporary file cancellation still applies. Only
        # the subsequent lp call hands it off.
        spool.write_raster_pdf(
            staged, path, r.raster_dpi, pages=kept,
            page_progress=self._page_status, report=Progress(self._job),
            sheet_pt=tuple(sorted(sheet)) if sheet else None)
        # On known stock the pixels are already fitted. Without it only the
        # queue knows the sheet, so Fit and Shrink are still its to apply, as
        # they are for the same settings sent as a vector PDF.
        spool.submit_pdf_to_cups(
            path, r.copies, r.color_mode, r.collate, r.duplex, r.duplex_edge,
            r.printer_name, FIXED if sheet else source.scale_idx, r.paper_key,
            self.reporter, paper_source=r.paper_source)

    def _draw_with_qt(self, source, staged, skipped):
        done = threading.Event()
        self._job.emit_data(("qt", (QtHandoff(
            self.request, source, staged, skipped, self.reporter, done),)))
        # Keep the staged page files alive until Qt draws them. On shutdown
        # the GUI may stop delivering events before this one.
        while not done.wait(0.2):
            self.reporter.check()
            if self._receiver_gone():
                break
