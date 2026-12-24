"""
Sending a document to paper.

Ghostscript and lp where they exist, Qt where they do not. Kept apart from the
dialog because none of it is about widgets: it takes a path, a page model and
the settings that were chosen, and it is the part that has to be right when the
print shop is billing for the output.
"""
import logging
import math
from PIL import Image
from PyQt6.QtGui import QPageLayout
from tools.ghostscript import ghostscript_binary, unlink
from tools.i18n import tr
from tools.render.document_cache import PDFIUM_LOCK as _pdfium_lock
from tools.render.document_cache import open_document as _open_pdf
from tools.printing.content import DOCUMENT, prepare_print_pdf
from tools.printing.handling import size_orientation
from tools.printing.progress import page_update

# The printer's own reader, not CUPS, draws the job: these queues pass the PDF
# through untouched, so the rewrite Ghostscript produces below is the only file
# the printer ever sees. Xerox firmware (observed on the AltaLink C8145) renders
# that rewrite's PDF 1.5 output as blank pages while the same rewrite at 1.7
# prints in full, and the source document (1.7) prints as is.
_GS_COMPAT = "1.7"


def _check_progress(report):
    if report is None:
        return
    check = getattr(report, "check", None)
    if check is not None:
        check()
    elif getattr(report, "cancelled", False):
        from tools.jobs import Cancelled
        raise Cancelled()


def _begin_handoff(report):
    begin = getattr(report, "begin_handoff", None)
    if begin is not None:
        begin()
    else:
        _check_progress(report)


def _run_reported(cmd, timeout, report):
    if hasattr(report, "begin_handoff"):
        return _run_capturing(cmd, timeout=timeout, progress=report)
    return _run_capturing(cmd, timeout)


def _run_capturing(cmd, timeout, progress=None):
    """subprocess.run with the shape every call to lp/lpstat/lpoptions/
    Ghostscript here wants: stdout and stderr captured as text, with whatever
    the child wrote in the system locale decoded leniently rather than
    raising on a byte Python cannot place.

    `timeout` has no default on purpose — the five call sites that share this
    disagree by more than an order of magnitude (an `lpstat` query answers in
    well under a second and gets ~10-15s; Ghostscript re-converting a whole
    print job gets 240s), and a shared default would read as a considered
    number when none was chosen for the caller doing the choosing.
    """
    import subprocess
    import time
    if progress is None or not hasattr(progress, "begin_handoff"):
        return subprocess.run(cmd, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    _check_progress(progress)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace")
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                _check_progress(progress)
                if deadline is not None and time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout)
    except BaseException:
        proc.kill()
        proc.communicate()
        raise


def _normalize_pdf(cmd, pages, page_progress, progress=None):
    """Read Ghostscript's page notices during the same pdfwrite invocation.

    A page notice marks its start. The next notice (or a successful exit)
    confirms completion. Ghostscript exposes no fraction within one page.
    Redirect stdout to a file so polling works on platforms where subprocess
    pipes cannot be selected, and let communicate drain stderr as usual.
    """
    if page_progress is None:
        return _run_reported(cmd, 240, progress)

    import re
    import subprocess
    import tempfile
    import time

    cmd = [arg for arg in cmd if arg != "-dQUIET"]
    _check_progress(progress)
    current = None
    stage = "Ghostscript: Seite wird normalisiert…"
    with tempfile.TemporaryDirectory() as folder:
        from pathlib import Path
        log = Path(folder, "stdout")
        with log.open("wb") as output, log.open("rb") as reader, \
                subprocess.Popen(cmd, stdout=output, stderr=subprocess.PIPE,
                                 text=True, errors="replace") as proc:
            deadline = time.monotonic() + 240
            pending = b""
            try:
                while True:
                    _check_progress(progress)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, 240)
                    try:
                        _, stderr = proc.communicate(timeout=min(0.1, remaining))
                    except subprocess.TimeoutExpired:
                        pass
                    chunk = reader.read(65536)
                    while chunk:
                        pending += chunk
                        *lines, pending = pending.split(b"\n")
                        for line in lines:
                            match = re.fullmatch(rb"Page ([0-9]+)", line.strip())
                            if match is None:
                                continue
                            index = int(match[1]) - 1
                            if not 0 <= index < len(pages) or (current is not None and index <= current):
                                continue
                            if current is not None:
                                page_update(page_progress, "normalize", pages, current, stage, 1)
                            current = index
                            page_update(page_progress, "normalize", pages, current, stage, steps=0)
                        chunk = reader.read(65536)
                    if proc.returncode is not None:
                        if proc.returncode == 0 and current is not None:
                            page_update(page_progress, "normalize", pages, current, stage, 1)
                        return subprocess.CompletedProcess(cmd, proc.returncode, "", stderr)
            except BaseException:
                proc.kill()
                proc.communicate()
                raise


# "Whatever the queue is already set to." Not a size: the option is left off
# the job entirely, so the printer's own default applies.
PAPER_PRINTER_DEFAULT = ""

# lp's spelling for a size that is not on any list — see the CUPS options
# documentation, which takes points, or a number with in/cm/mm after it.
_CUSTOM_PREFIX = "Custom."


def _feed_media_name(paper_key):
    """Name custom stock by dimensions in canonical portrait feed axes."""
    from tools.paper import custom_sizes
    # Encoded Custom.… keys carry dimensions themselves and take precedence
    # over any same-named shop entry, just as paper_size_pt() does.
    shop_size = None if paper_key.startswith(_CUSTOM_PREFIX) else custom_sizes().get(paper_key)
    if shop_size is not None:
        # A shop's local label is not necessarily a media name understood by
        # CUPS. Send the actual dimensions used for the prepared sheet.
        width, height = sorted(shop_size)
        return f"{_CUSTOM_PREFIX}{width:.4f}x{height:.4f}"
    if paper_key.startswith(_CUSTOM_PREFIX):
        spec = paper_key[len(_CUSTOM_PREFIX):]
        for suffix in ("mm", "cm", "in", ""):
            if spec.endswith(suffix):
                dims = spec[:-len(suffix)] if suffix else spec
                w, h = dims.lower().split("x", 1)
                if float(w) > float(h):
                    return f"{_CUSTOM_PREFIX}{h}x{w}{suffix}"
                break
    return paper_key


def custom_paper_key(width_mm, height_mm):
    """The lp media name for a sheet given in millimetres."""
    return f"{_CUSTOM_PREFIX}{width_mm:g}x{height_mm:g}mm"


def paper_size_pt(paper_key):
    """(width, height) in points for an lp media name, or None when the size
    is not ours to decide.

    None means two different things that want the same handling: the operator
    asked for the printer's own default, or named a size this application has
    never heard of. Either way, guessing is worse than not knowing — the table
    below used to answer A4 for anything it did not recognise, so choosing
    SRA3 on a press that has SRA3 loaded printed an A4-sized area on it and
    left the rest of the sheet blank.
    """
    if not paper_key:
        return None
    if paper_key.startswith(_CUSTOM_PREFIX):
        spec = paper_key[len(_CUSTOM_PREFIX):]
        factor = 1.0  # an unsuffixed Custom size is in points
        for suffix, conversion in (("mm", 72 / 25.4), ("cm", 72 / 2.54), ("in", 72)):
            if spec.endswith(suffix):
                spec, factor = spec[:-len(suffix)], conversion
                break
        try:
            w, h = (float(v) * factor for v in spec.lower().split("x", 1))
        except ValueError:
            return None
        return (w, h) if all(math.isfinite(v) and v > 0 for v in (w, h)) else None
    from tools.paper import size_pt
    return size_pt(paper_key)


def print_path_redraws_the_page(pdf_path, page_index=0, timeout=30, *, progress=None):
    """Whether the print path lays a page out differently from the preview.

    The preview is drawn by pdfium; the printed job is a PDF that Ghostscript
    rewrites and the printer interprets. Where the two disagree about a font,
    the paper comes back with the text in different places, or a different
    size, than the operator approved on screen.

    Asking which pathology is present — a font that is only referenced, a
    broken embedded one, a Type 3, a bad CID map — means guessing, and each
    guess misses the others. This asks the question the operator actually has
    instead: put the page through the print path, draw the result with the
    preview's own renderer, and see whether it still looks the same.

    True only when they visibly differ. None when it could not be checked at
    all, so a machine without Ghostscript stays quiet rather than crying wolf.
    """
    import os
    import tempfile
    from tools.jobs import Cancelled
    from tools.printing.content import prepare_print_page

    gs_bin = ghostscript_binary()
    if not gs_bin:
        return None

    one = through = None
    try:
        # Preparing only the compared page keeps this check independent of
        # document length and makes it use the same content as the preview.
        fd, one = tempfile.mkstemp(suffix="_one.pdf")
        os.close(fd)
        fd, through = tempfile.mkstemp(suffix="_gs.pdf")
        os.close(fd)
        prepare_print_page(pdf_path, page_index, one, DOCUMENT, progress=progress)
        cmd = [
            gs_bin, "-dBATCH", "-dNOPAUSE", "-dQUIET", "-sDEVICE=pdfwrite",
            "-dAutoRotatePages=/None", f"-dCompatibilityLevel={_GS_COMPAT}",
            "-dPDFSETTINGS=/printer", "-dEmbedAllFonts=true", "-dSubsetFonts=true",
            f"-sOutputFile={through}", one]
        if progress is None:
            r = _run_capturing(cmd, timeout=timeout)
        else:
            r = progress.run(cmd, timeout=timeout, text=True, errors="replace")
        if r.returncode != 0 or not os.path.getsize(through):
            return None

        def ink(path):
            with _pdfium_lock:
                doc = _open_pdf(path)
                try:
                    page = doc[0]
                    try:
                        bitmap = page.render(scale=1.5, fill_color=(255, 255, 255, 255))
                        try:
                            pil = bitmap.to_pil().convert("L")
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
                finally:
                    doc.close()
            from PIL import ImageOps
            return ImageOps.invert(pil).getbbox(), pil.size

        _check_progress(progress)
        a, size_a = ink(one)
        _check_progress(progress)
        b, size_b = ink(through)
        if a is None or b is None or size_a != size_b:
            # A page that is blank either side of the conversion says nothing
            # about fonts, and a page that changed size is a different report.
            return None if (a is None) != (b is None) else False

        # Compare where the ink sits, relative to the sheet. Antialiasing and
        # Ghostscript's re-encoding move edges by a pixel or so on a page that
        # is really unchanged; a substituted font moves them much further.
        w, h = size_a
        tol = max(3.0, 0.004 * max(w, h))
        return any(abs(x - y) > tol for x, y in zip(a, b))
    except Cancelled:
        raise
    except Exception:
        logging.debug("print: could not compare the print path with the preview",
                      exc_info=True)
        return None
    finally:
        unlink(one, through)


def printer_options(printer_name, timeout=10):
    """What one queue offers, as {keyword: (label, choices, default)}.

    Parsed from `lpoptions -p NAME -l`, which is what CUPS documents as the way
    to list a printer's own options, and reports one per line:

        InputSlot/Media Source: Auto *Tray1 Tray2 Manual

    The starred choice is the option list's default. Keywords are PPD names on a
    driver queue (InputSlot, MediaType, OutputBin) and IPP names on a driverless
    one (media-source, media-type), so callers ask for both spellings rather
    than assuming which kind of queue this is.
    """
    options = {}
    if not printer_name or printer_name in ("lp", "none"):
        return options
    try:
        r = _run_capturing(["lpoptions", "-p", printer_name, "-l"], timeout)
    except Exception:
        logging.debug("printer_options: lpoptions failed for %s", printer_name,
                      exc_info=True)
        return options
    if r.returncode:
        logging.info("printer_options: lpoptions failed for %s (rc=%s)",
                     printer_name, r.returncode)
        return options
    for line in r.stdout.splitlines():
        head, sep, rest = line.partition(":")
        if not sep:
            continue
        keyword, _, label = head.strip().partition("/")
        choices, default = [], None
        for choice in rest.split():
            if choice.startswith("*"):
                choice = choice[1:]
                default = choice
            choices.append(choice)
        if keyword and choices:
            options[keyword] = (label or keyword, choices, default)
    if not options:
        # Worth a line in the log: if the queue answers nothing, the dialog
        # falls back to Qt's guess and the user sees defaults they did not set.
        logging.info("printer_options: %s reported no options (rc=%s)",
                     printer_name, r.returncode)
    return options


# The paper tray, in the two spellings a queue may use for it. GTK's print
# dialog and Qt's both key on InputSlot; driverless queues report media-source.
PAPER_SOURCE_KEYWORDS = ("InputSlot", "media-source")


def _ipp_queue_attributes(printer_name, attribute, timeout):
    """Ask the local CUPS queue, which may report more than its driver options."""
    import os
    import shutil
    import tempfile
    from urllib.parse import quote

    if not printer_name or printer_name in ("lp", "none") or not shutil.which("ipptool"):
        return ""
    script = None
    try:
        fd, script = tempfile.mkstemp(suffix=".test")
        with os.fdopen(fd, "w") as f:
            f.write("{\n"
                    "    OPERATION Get-Printer-Attributes\n"
                    "    GROUP operation-attributes-tag\n"
                    "    ATTR charset attributes-charset utf-8\n"
                    "    ATTR naturalLanguage attributes-natural-language en\n"
                    "    ATTR uri printer-uri $uri\n"
                    f"    ATTR keyword requested-attributes {attribute}\n"
                    "}\n")
        uri = f"ipp://localhost/printers/{quote(printer_name, safe='')}"
        r = _run_capturing(["ipptool", "-tv", uri, script], timeout=timeout)
        return r.stdout or ""
    except Exception:
        logging.debug("could not read %s from %s", attribute, printer_name,
                      exc_info=True)
        return ""
    finally:
        if script:
            unlink(script)


_IPP_SIDES = {"one-sided": None, "two-sided-long-edge": "long",
              "two-sided-short-edge": "short"}


def _ipp_sides_default(printer_name):
    import re

    out = _ipp_queue_attributes(printer_name, "sides-default", timeout=3)
    # ipptool exits nonzero for a duplicate attribute even when the IPP
    # request succeeded. Inspect the status and both values, in either order.
    if not re.search(r"^\s*status-code = successful-[\w-]+\b", out, re.M):
        return None
    sides = set(re.findall(r"^\s*sides-default \(keyword\) = ([\w-]+)\s*$",
                           out, re.M)) & _IPP_SIDES.keys()
    if len(sides) > 1:
        logging.info("queue_defaults: %s reports conflicting sides-default values: %s",
                     printer_name, sorted(sides))
        return "one-sided"
    return next(iter(sides), None)


def queue_defaults(printer_name, *, options=None):
    """What the queue itself is set to: duplex and colour.

    Read from CUPS rather than from Qt. QPrinterInfo.defaultPageSize() and
    defaultDuplexMode() are what this used to ask, and on a CUPS queue they are
    not reliable — the note on the duplex control records defaultDuplexMode()
    reporting DuplexNone for printers that plainly duplex. Prefer the queue's
    IPP sides-default; the starred driver option can disagree with a one-sided
    system setting, as on Copy_1 and Copy_2. Use the option list as a fallback.

    The queue's paper size is deliberately not part of this. Applying it named
    a size on the job — "whatever this queue is set to" became the size said
    out loud, and therefore an override — and the job then printed an A4 area
    on SRA3 stock (see _apply_queue_info_now in the dialog).

    Any key the queue does not answer for is left out rather than guessed.
    """
    if options is None:
        options = printer_options(printer_name)
    found = {}

    # Apply duplex only for an understood system default. A driver may
    # report "Off" or a vendor-specific value instead of "None".
    def listed_default(keyword):
        entry = options.get(keyword)
        return (entry[2] or "").lower() if entry else None

    for default, modes in (
        (_ipp_sides_default(printer_name), _IPP_SIDES),
        (listed_default("sides"), _IPP_SIDES),
        (listed_default("Duplex"),
         {"none": None, "off": None, "simplex": None,
          "duplexnotumble": "long", "duplextumble": "short"}),
    ):
        if default in modes:
            edge = modes[default]
            found["duplex"] = edge is not None
            found["duplex_edge"] = edge or "long"
            break

    # QPrinterInfo.defaultColorMode() has reported grayscale for colour CUPS
    # queues here. The bitmap path uses QPrinter, so resolve its "printer
    # default" from the queue instead of inheriting that unreliable guess.
    for keyword in ("print-color-mode", "ColorModel"):
        if keyword in options:
            default = (options[keyword][2] or "").lower()
            if default:
                found["color_mode"] = (
                    "mono" if default in ("monochrome", "gray", "grayscale", "k")
                    else "color")
                break
    logging.info("queue_defaults: %s -> %s", printer_name, found or "nothing")
    return found


def ready_media(printer_name, timeout=15):
    """What paper is actually loaded, per tray: {media-source: (w_mm, h_mm)}.

    "Wie im Drucker eingestellt" sends no size, so CUPS fills in the queue's
    *default* one. That is not the same thing as what is in the tray the
    operator just picked, and when the two disagree the printer refuses the
    job: a press with A3 in the chosen tray, asked for a job whose size
    defaulted to A4, answers that it does not have the right paper.

    IPP knows the answer. media-col-ready is the loaded stock, reported per
    source, which is what "as set in the printer" ought to mean. Returns {}
    when the printer cannot say — an older queue, no network, no ipptool — and
    the caller then behaves as it did before.
    """
    import re
    out = _ipp_queue_attributes(printer_name, "media-col-ready", timeout)

    ready = {}
    # One collection per tray:
    #   {media-size={x-dimension=29700 y-dimension=42000} media-source=tray-2 ...}
    # Dimensions are hundredths of a millimetre, per PWG 5101.1.
    for block in re.findall(r"\{[^{}]*\{[^{}]*\}[^{}]*\}", out):
        src = re.search(r"media-source=([\w-]+)", block)
        x   = re.search(r"x-dimension=(\d+)", block)
        y   = re.search(r"y-dimension=(\d+)", block)
        if src and x and y:
            ready[src.group(1)] = (int(x.group(1)) / 100.0,
                                   int(y.group(1)) / 100.0)
    return ready


def media_for_tray(printer_name, source):
    """The lp media name for whatever is loaded in `source`, or "" if unknown.

    A name from the table when the loaded size matches one, so the driver sees
    something it recognises, and an explicit Custom otherwise — better than
    saying nothing and letting a default that contradicts the tray decide.
    """
    if not source:
        return ""
    loaded = ready_media(printer_name).get(source)
    if not loaded:
        return ""
    from tools.paper import all_sizes
    w_mm, h_mm = sorted(loaded)
    for name, size in all_sizes().items():
        w_pt, h_pt = sorted(size)
        if (abs(w_pt * 25.4 / 72.0 - w_mm) < 1.5
                and abs(h_pt * 25.4 / 72.0 - h_mm) < 1.5):
            return name
    return custom_paper_key(round(w_mm, 1), round(h_mm, 1))


def paper_sources(printer_name, *, options=None):
    """(keyword, choices, default) for the paper tray, or None if the queue
    does not offer a choice of one."""
    if options is None:
        options = printer_options(printer_name)
    for keyword in PAPER_SOURCE_KEYWORDS:
        if keyword in options:
            _label, choices, default = options[keyword]
            if len(choices) > 1:
                return keyword, choices, default
    return None


def recenter_on_paper(src_path, dest_path, paper_w_pt, paper_h_pt, factor=1.0):
    """Centre displayed content on a full sheet at a fixed scale."""
    _place_on_sheet(src_path, dest_path, paper_w_pt, paper_h_pt, FIXED, factor * 100)


def write_subset_pdf(pdf_path, model, pages, dest_path, *, page_progress=None,
                     progress=None):
    """Write a subset of pages (with rotations) to dest_path."""
    from pypdf import PdfReader, PdfWriter
    from tools.pagebox import add_turned_page, check_form_field_collisions
    readers = {}
    def _rdr(p):
        if p not in readers:
            readers[p] = PdfReader(p, strict=False)
        return readers[p]

    writer = PdfWriter()
    skipped = []
    field_owners = {}
    seen_field_trees = {}
    try:
        for index, pos in enumerate(pages):
            _check_progress(progress)
            stage = "Seite wird zusammengestellt…"
            page_update(page_progress, "collect", pages, index, stage)
            try:
                uid = model.order[pos]
                src_path, orig = model.page_source(uid, pdf_path)
                rot = model.get_rotation(uid)
                page = _rdr(src_path).pages[orig]
                add_turned_page(writer, page, rot)
            except Exception:
                logging.exception("print subset: could not read page %d", pos + 1)
                skipped.append(pos + 1)
            else:
                # PDFium regenerates appearances from the subset's form
                # catalog. Same-name fields from different PDFs can otherwise
                # make both pages print the first document's value.
                check_form_field_collisions(page, src_path, field_owners, seen_field_trees)
                page_update(page_progress, "collect", pages, index, stage, 1)
        if not writer.pages:
            raise RuntimeError(tr("Keine Seiten konnten gelesen werden (Datei beschädigt?)."))
        _check_progress(progress)
        with open(dest_path, "wb") as f:
            writer.write(f)
    finally:
        try:
            writer.close()
        except Exception:
            logging.debug("print subset: could not close writer", exc_info=True)
        for r in readers.values():
            try: r.close()
            except Exception: pass   # inside a finally: anything raised here would
                                     # replace the error that brought us in
    return skipped


def prerender_for_qt(pdf_path, model, pages, color_mode, scale_idx, orient_idx,
                     paper_key, qt_dpi, hw_margin_mm, report, scale_pct=100,
                     comments_forms=DOCUMENT, physical=False, *, page_progress=None,
                     on_page=None):
    """Rasterise PDF pages via pypdfium2 in background.

    No QPrinter usage here — Qt objects must stay on the GUI thread.
    Dimensions are computed directly from paper points × DPI / 72.

    Returns (rendered_list, skipped_list).
    rendered_list items: (pil_image, page_orient, target_w_px, target_h_px)
    """

    # With the paper left to the printer there is no sheet to rasterise onto,
    # so each page is drawn at its own size and the printer places it. Falling
    # back to A4 here is what made an SRA3 job come out A4-sized.
    sheet = paper_size_pt(paper_key)
    # Custom stock can be entered landscape-first. Orientation selects axes,
    # independently of the order in which its dimensions were entered.
    pw_pt, ph_pt = sorted(sheet) if sheet else (0.0, 0.0)
    full_bleed   = hw_margin_mm < 0.5
    margin_px    = 0 if full_bleed else max(0, int(hw_margin_mm / 25.4 * qt_dpi))

    def _target_dims(landscape, page_w_pt, page_h_pt):
        if sheet:
            w_pt, h_pt = (ph_pt, pw_pt) if landscape else (pw_pt, ph_pt)
        else:
            # No sheet was chosen, so the page is its own target: it goes out
            # at the size it is, onto whatever the printer has loaded.
            w_pt, h_pt = page_w_pt, page_h_pt
        margin = margin_px if sheet else 0
        w_px = max(1, int(w_pt * qt_dpi / 72) - 2 * margin)
        h_px = max(1, int(h_pt * qt_dpi / 72) - 2 * margin)
        return w_px, h_px

    rendered    = []
    skipped     = []
    produced    = 0
    pdfium_doc  = None
    sub_tmp = prep_tmp = oriented_tmp = None

    try:
        _check_progress(report)
        # Same file the Ghostscript path sends: subset, then form values
        # baked in and comments filtered. Rendering the original here
        # showed filled fields (pdfium draws them) while the GS job
        # printed them empty.
        import tempfile, os
        fd, sub_tmp = tempfile.mkstemp(suffix="_qt_sub.pdf"); os.close(fd)
        fd, prep_tmp = tempfile.mkstemp(suffix="_qt_prep.pdf"); os.close(fd)
        subset_skipped = write_subset_pdf(
            pdf_path, model, pages, sub_tmp, page_progress=page_progress,
            progress=report)
        kept = [p for p in pages if (p + 1) not in subset_skipped]
        skipped = list(subset_skipped)
        prepare_print_pdf(sub_tmp, prep_tmp, comments_forms, progress=report)
        render_src = prep_tmp

        if physical and orient_idx == 0:
            fd, oriented_tmp = tempfile.mkstemp(suffix="_qt_oriented.pdf")
            os.close(fd)
            _scale_pages(render_src, oriented_tmp, 1.0,
                         orient_to=(pw_pt, ph_pt) if sheet else None,
                         pages=kept, page_progress=page_progress, progress=report)
            render_src = oriented_tmp

        with _pdfium_lock:
            pdfium_doc = _open_pdf(render_src)
            n = len(pdfium_doc)
        for i in range(n):
            _check_progress(report)
            orig_pos = kept[i] if i < len(kept) else i
            stage = "Seite wird gerendert…"
            if page_progress is None:
                report(tr("Rendere Seite {i} / {total}…").format(i=i + 1, total=n))
            page_update(page_progress, "render", kept, i, stage, steps=0)
            try:
                with _pdfium_lock:
                    pdfpage = pdfium_doc[i]
                    try:
                        pdfw    = pdfpage.get_width()
                        pdfh    = pdfpage.get_height()

                        if physical and orient_idx == 0 and sheet:
                            page_is_ls = False  # rotation is already in the pixels
                        else:
                            axes, _ = size_orientation(sheet, orient_idx, (pdfw, pdfh))
                            if axes:
                                page_is_ls = axes[0] > axes[1]
                            else:
                                page_is_ls = orient_idx == 2 or (orient_idx == 0 and pdfw > pdfh)
                        page_orient = (QPageLayout.Orientation.Landscape
                                       if page_is_ls
                                       else QPageLayout.Orientation.Portrait)

                        target_w, target_h = _target_dims(page_is_ls, pdfw, pdfh)

                        scale_fit = min(target_w / max(pdfw, 1),
                                        target_h / max(pdfh, 1))
                        scale_100 = qt_dpi / 72.0
                        if scale_idx == 0:
                            scale = scale_fit
                        elif scale_idx == 1:
                            scale = scale_100 * (scale_pct / 100.0)
                        else:
                            scale = min(scale_100, scale_fit)

                        bm  = pdfpage.render(scale=scale,
                                            optimize_mode="print")
                        try:
                            stage = "Seitenbild wird für die Ausgabe vorbereitet…"
                            page_update(page_progress, "render", kept, i, stage, 1, 2)
                            pil = (bm.to_pil().convert("L") if color_mode == "mono"
                                   else bm.to_pil().convert("RGB"))
                        finally:
                            bm.close()
                    finally:
                        pdfpage.close()

                if physical and sheet and page_is_ls:
                    # Send the selected landscape layout in portrait device
                    # coordinates, just like the vector spool path. The whole
                    # sheet turns, including any margins and clipping.
                    pil = pil.transpose(Image.Transpose.ROTATE_270)
                    page_orient = QPageLayout.Orientation.Portrait
                    target_w, target_h = target_h, target_w
            except Exception:
                _check_progress(report)
                logging.exception("Qt render: page %d", orig_pos + 1)
                skipped.append(orig_pos + 1)
                continue

            # Staging is part of output, so a failed write must fail the
            # job instead of silently publishing fewer pages.
            _check_progress(report)
            item = (pil, page_orient, target_w, target_h)
            if on_page is None:
                rendered.append(item)
            else:
                on_page(item)
            produced += 1
            page_update(page_progress, "render", kept, i, stage, 2, 2)
    finally:
        with _pdfium_lock:
            if pdfium_doc is not None:
                try: pdfium_doc.close()
                except Exception: pass
        unlink(sub_tmp, prep_tmp, oriented_tmp)

    if not produced:
        raise RuntimeError(tr("Keine Seiten konnten gerendert werden."))
    return rendered, skipped


# The three scaling modes, in the order the dialog's radio buttons sit in
# (tools/printing/dialog.py: An Seite anpassen / Feste Groesse / Auf
# bedruckbaren Bereich verkleinern).
FIT, FIXED, SHRINK = 0, 1, 2


def _scaling_options(scale_idx):
    """The lp options that say whether the printer may resize the page.

    One place, because this decision used to be made in two that could
    disagree — and did. "An Seite anpassen" asked CUPS to fit the page with
    `fit-to-page`, and then an unrelated if/elif chain further down also sent
    `print-scaling=none`. CUPS settles that pair by not scaling at all:
    measured against pdftopdf, an A6 page on A4 came back at 1.000 instead of
    the 1.835 the fit asked for. The option silently did nothing, which is
    exactly what it looked like from the paper tray.

    Fitting sends both spellings, the way the duplex keywords above do: the
    IPP attribute for queues that speak it, the older boolean for those that
    do not. Those two agree — both measured at 1.835 — so whichever the queue
    picks is the same answer, unlike the pair that caused the bug.
    """
    if scale_idx == FIT:
        return ["print-scaling=fit", "fit-to-page"]
    if scale_idx == SHRINK:
        # Shrink-only. auto-fit scales a page down into the imageable area and
        # leaves a smaller one at its own size (measured: A3 -> 0.647, A6 ->
        # 1.000). fit-to-page is deliberately NOT sent alongside it here: it
        # enlarges, which is the one thing this mode promises never to do.
        return ["print-scaling=auto-fit"]
    # Feste Groesse: print it at the size asked for, whatever that is.
    return ["print-scaling=none"]


def _place_on_sheet(src_path, dest_path, paper_w_pt, paper_h_pt,
                    scale_idx, scale_pct, auto_orient=False, *,
                    physical=False, margin_pt=0.0, pages=(), page_progress=None,
                    progress=None):
    """Put every page on a sheet of the given size.

    Fit scales up and down so the page fills the sheet. Shrink only scales
    down. Feste Größe uses the percentage (100 is the page's own size) and
    centres it, which is what Acrobat does for Adobe PDF — there is no
    printer left to apply print-scaling= afterwards. Automatic PDF output
    chooses sheet axes per displayed page. Physical output uses portrait
    feed coordinates and composes any turn before the document leaves us.
    """
    import pikepdf
    from tools.pagebox import (_display_matrix, _inherited_rotate, _mat_mul,
                               _visible_box, _visible_size, apply_visible_transform)
    with pikepdf.open(src_path) as pdf:
        if not pdf.pages:
            raise RuntimeError(tr("Re-centre: keine Seiten."))
        # One factor per page: mixed sizes must not share the first page's.
        # Fitted from the displayed size. The MediaBox is the sheet a crop
        # hid, and fitting that brought the hidden drawing back.
        for i, page in enumerate(pdf.pages):
            _check_progress(progress)
            stage = "Seitenlayout wird angewendet…"
            page_update(page_progress, "layout", pages, i, stage)
            box = _visible_box(page)
            dw, dh = _visible_size(page)
            display = _display_matrix(box, _inherited_rotate(page))
            sheet_w, sheet_h = paper_w_pt, paper_h_pt
            if physical and auto_orient:
                sheet, turn = size_orientation((paper_w_pt, paper_h_pt),
                                               0, (dw, dh), physical=True)
                sheet_w, sheet_h = sheet
                if turn:
                    display = _mat_mul(display, _clockwise_turn(dw))
                    dw, dh = dh, dw
            elif auto_orient:
                (sheet_w, sheet_h), _ = size_orientation(
                    (paper_w_pt, paper_h_pt), 0, (dw, dh))
            fit = min(max(1.0, sheet_w - 2*margin_pt) / max(dw, 1.0),
                      max(1.0, sheet_h - 2*margin_pt) / max(dh, 1.0))
            if scale_idx == FIXED:
                factor = scale_pct / 100.0
            elif scale_idx == FIT:
                factor = fit
            else:
                factor = min(1.0, fit)
            w1, h1 = dw * factor, dh * factor
            tx = (sheet_w - w1) / 2.0
            ty = (sheet_h - h1) / 2.0
            placed = _mat_mul(
                display,
                _mat_mul((factor, 0.0, 0.0, factor, 0.0, 0.0),
                         (1.0, 0.0, 0.0, 1.0, tx, ty)))
            if physical and sheet_w > sheet_h:
                placed = _mat_mul(placed, _clockwise_turn(sheet_w))
                sheet_w, sheet_h = sheet_h, sheet_w
            apply_visible_transform(page, pdf, placed, box, sheet_w, sheet_h)
            page_update(page_progress, "layout", pages, i, stage, 1)
        _check_progress(progress)
        pdf.save(dest_path)


def _clockwise_turn(width):
    return (0.0, -1.0, 1.0, 0.0, 0.0, width)


def _scale_pages(src_path, dest_path, factor, orient_to=None, *, pages=(),
                 page_progress=None, progress=None):
    """Bake displayed geometry, optionally turning pages to match known stock.

    Fitting remains separate: a rotated page keeps its physical dimensions so
    CUPS can fit/shrink to the driver's actual imageable area. A missing stock
    size preserves the displayed axes, rather than guessing a target sheet.
    """
    import pikepdf
    from tools.pagebox import (_display_matrix, _inherited_rotate, _mat_mul,
                               _visible_box, _visible_size, apply_visible_transform)
    with pikepdf.open(src_path) as pdf:
        if not pdf.pages:
            raise RuntimeError(tr("Re-centre: keine Seiten."))
        for i, page in enumerate(pdf.pages):
            _check_progress(progress)
            stage = "Seitenlayout wird angewendet…"
            page_update(page_progress, "layout", pages, i, stage)
            box = _visible_box(page)
            dw, dh = _visible_size(page)
            display = _display_matrix(box, _inherited_rotate(page))
            _, turn = size_orientation(orient_to, 0, (dw, dh), physical=True)
            if turn:
                # Clockwise quarter turn in displayed PDF coordinates. Bake
                # it into content; downstream filters need no /Rotate support.
                display = _mat_mul(display, _clockwise_turn(dw))
                dw, dh = dh, dw
            placed = _mat_mul(display, (factor, 0.0, 0.0, factor, 0.0, 0.0))
            apply_visible_transform(page, pdf, placed, box, dw * factor, dh * factor)
            page_update(page_progress, "layout", pages, i, stage, 1)
        _check_progress(progress)
        pdf.save(dest_path)


def build_print_pdf(pdf_path, model, pages, dest_path, *,
                    color_mode="auto", scale_idx=FIT, scale_pct=100,
                    paper_key="", orient_idx=0, comments_forms=DOCUMENT,
                    report=None, page_progress=None):
    """Write the PDF Acrobat's "Adobe PDF" printer would have saved.

    The pages are the ones the operator picked, with form values baked in
    and comments filtered the same way a paper job is. Fit, Shrink and
    Feste Größe are applied here because nothing downstream will do it.
    One copy — a copy count is a printer setting, and Acrobat leaves it
    off for this target. Returns the 1-based page numbers that could not
    be read, the same list print_via_gs returns.
    """
    import os
    import shutil
    import tempfile
    report = report or (lambda *_a: None)
    sub_tmp = prep_tmp = norm_tmp = placed_tmp = staged_tmp = None
    try:
        sub_fd, sub_tmp = tempfile.mkstemp(suffix="_pdfsub.pdf")
        os.close(sub_fd)
        prep_fd, prep_tmp = tempfile.mkstemp(suffix="_pdfprep.pdf")
        os.close(prep_fd)
        report(tr("Seiten zusammenstellen… ({count})").format(count=len(pages)))
        skipped = write_subset_pdf(
            pdf_path, model, pages, sub_tmp, page_progress=page_progress,
            progress=report)
        kept = [p for p in pages if p + 1 not in skipped]
        prepare_print_pdf(sub_tmp, prep_tmp, comments_forms, progress=report)
        src = prep_tmp

        gs_bin = ghostscript_binary()
        if color_mode == "mono" and not gs_bin:
            raise RuntimeError(tr("Graustufen-PDF benötigt Ghostscript (gs)."))
        if gs_bin:
            norm_fd, norm_tmp = tempfile.mkstemp(suffix="_pdfnorm.pdf")
            os.close(norm_fd)
            report(tr("PDF wird geschrieben…"))
            gs_cmd = [
                gs_bin, "-dBATCH", "-dNOPAUSE", "-dQUIET",
                "-sDEVICE=pdfwrite",
                "-dAutoRotatePages=/None",
                f"-dCompatibilityLevel={_GS_COMPAT}",
                "-dPDFSETTINGS=/printer",
                "-dEmbedAllFonts=true",
                "-dSubsetFonts=true",
            ]
            if color_mode == "mono":
                # The file is the output, so grayscale has to be in it.
                # A paper job leaves the colour and asks the queue instead.
                gs_cmd += ["-sColorConversionStrategy=Gray",
                           "-sProcessColorModel=DeviceGray"]
            else:
                gs_cmd += ["-sColorConversionStrategy=LeaveColorUnchanged"]
            gs_cmd += [f"-sOutputFile={norm_tmp}", src]
            r = _normalize_pdf(gs_cmd, kept, page_progress, progress=report)
            if r.returncode == 0 and os.path.getsize(norm_tmp) > 100:
                src = norm_tmp
            else:
                if color_mode == "mono":
                    raise RuntimeError(tr(
                        "Ghostscript (gs) konnte das Graustufen-PDF nicht erstellen."))
                logging.warning("print to pdf: ghostscript failed (rc=%s): %s",
                                r.returncode, (r.stderr or "")[:300])

        sheet = paper_size_pt(paper_key)
        if sheet:
            axes, _ = size_orientation(sheet, orient_idx, (0, 0))
            placed_fd, placed_tmp = tempfile.mkstemp(suffix="_pdfplace.pdf")
            os.close(placed_fd)
            _place_on_sheet(src, placed_tmp, *axes,
                            scale_idx, scale_pct, auto_orient=(orient_idx == 0),
                            pages=kept, page_progress=page_progress, progress=report)
            src = placed_tmp
        elif scale_idx == FIXED and scale_pct and scale_pct != 100:
            placed_fd, placed_tmp = tempfile.mkstemp(suffix="_pdfpct.pdf")
            os.close(placed_fd)
            _scale_pages(src, placed_tmp, scale_pct / 100.0,
                         pages=kept, page_progress=page_progress, progress=report)
            src = placed_tmp

        fd, staged_tmp = tempfile.mkstemp(
            prefix=".folio-print-", suffix=".pdf",
            dir=os.path.dirname(os.path.abspath(dest_path)))
        os.close(fd)
        shutil.copyfile(src, staged_tmp)
        _check_progress(report)
        _begin_handoff(report)
        os.replace(staged_tmp, dest_path)
        staged_tmp = None
        return skipped
    finally:
        unlink(sub_tmp, prep_tmp, norm_tmp, placed_tmp, staged_tmp)


def write_raster_pdf(rendered, dest_path, dpi, *, pages=(), page_progress=None,
                     report=None, sheet_pt=None):
    """Wrap already-rasterised print pages into a PDF of the right sheet size.

    "Als Bitmap" for Print to PDF. A raster may occupy only part of the
    selected sheet (fixed size or shrink). Position it on a PDF page of the
    selected size, rather than using the raster's own dimensions as paper.
    Embedding the existing pixels avoids allocating another full-sheet bitmap,
    especially for a small image on large-format stock.
    """
    if not rendered:
        raise RuntimeError(tr("Keine Seiten konnten gerendert werden."))
    import os
    import tempfile
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    points_per_pixel = 72.0 / float(dpi or 72)
    fd, staged = tempfile.mkstemp(
        prefix=".folio-print-", suffix=".pdf",
        dir=os.path.dirname(os.path.abspath(dest_path)))
    os.close(fd)
    published = False
    try:
        pdf = canvas.Canvas(staged)
        written = 0
        for i, (image, _orient, width, height) in enumerate(rendered):
            _check_progress(report)
            stage = "Seite wird in die PDF-Datei geschrieben…"
            page_update(page_progress, "output", pages, i, stage, steps=0)
            loaded = isinstance(image, (str, os.PathLike))
            if loaded:
                with Image.open(image) as src:
                    image = src.copy()
            try:
                # A CUPS bitmap is already scaled to the printable area.
                # It still needs the full stock around it for fixed-size feed.
                sheet_w, sheet_h = sheet_pt or (
                    width * points_per_pixel, height * points_per_pixel)
                image_w = image.width * points_per_pixel
                image_h = image.height * points_per_pixel
                pdf.setPageSize((sheet_w, sheet_h))
                pdf.drawImage(ImageReader(image),
                              (sheet_w - image_w) / 2, (sheet_h - image_h) / 2,
                              width=image_w, height=image_h)
                pdf.showPage()
                written += 1
                page_update(page_progress, "output", pages, i, stage, 1)
            finally:
                if loaded:
                    image.close()
        if not written:
            raise RuntimeError(tr("Keine Seiten konnten gerendert werden."))
        pdf.save()
        _check_progress(report)
        _begin_handoff(report)
        os.replace(staged, dest_path)
        published = True
    finally:
        if not published:
            unlink(staged)


def print_via_gs(pdf_path, model, pages, copies, color_mode, collate, duplex,
                  duplex_edge, printer_name, scale_idx,
                  paper_key, orient_idx, report,
                  paper_source=None, scale_pct=100, comments_forms=DOCUMENT,
                  hw_margin_mm=0.0, *, page_progress=None):
    """Full-quality print via Ghostscript + CUPS/lp.

    Ghostscript normalises, embeds fonts and applies the colour conversion.
    Who resizes the page depends on the mode, and only ever one of them does:

    * Automatic Fit/Shrink leave scaling to CUPS for the actual imageable area.
      An explicit orientation on known stock needs the fit baked in as well:
      some filters turn mismatched page shapes during fitting, even with
      auto-rotation disabled. Compose the selected layout and turn a whole
      landscape sheet into canonical portrait feed coordinates.
    * Automatic orientation is baked into the PDF. Known stock uses canonical
      portrait axes throughout the physical job; landscape sources are turned
      in their content before any fitting. CUPS is told not to rotate again.
    * "Feste Groesse" places each page at the requested percentage before
      normalisation. Ghostscript must not clip the unscaled page first.
    """
    import tempfile, os

    # None = the operator left the paper to the printer. There is then no
    # sheet for this side to reason about, and nothing about it is sent: the
    # queue's own default applies, which is the only thing that can be right
    # for a size this application does not know.
    oriented, _ = size_orientation(paper_size_pt(paper_key), orient_idx, (0, 0))
    sheet = oriented is not None
    pw_pt, ph_pt = oriented if sheet else (0.0, 0.0)

    sub_tmp = prep_tmp = norm_tmp = None
    scaled_tmps = []
    try:
        sub_fd, sub_tmp = tempfile.mkstemp(suffix="_sub.pdf")
        os.close(sub_fd)
        prep_fd, prep_tmp = tempfile.mkstemp(suffix="_prep.pdf")
        os.close(prep_fd)
        _check_progress(report)
        report(tr("Seiten zusammenstellen… ({count})").format(count=len(pages)))
        skipped = write_subset_pdf(
            pdf_path, model, pages, sub_tmp, page_progress=page_progress,
            progress=report)
        kept = [p for p in pages if (p + 1) not in skipped]
        prepare_print_pdf(sub_tmp, prep_tmp, comments_forms, progress=report)
        print_src = prep_tmp

        fixed_sheet = sheet and (scale_idx == FIXED or orient_idx != 0)
        if fixed_sheet:
            placed_fd, placed_tmp = tempfile.mkstemp(suffix="_oriented.pdf")
            os.close(placed_fd)
            scaled_tmps.append(placed_tmp)
            margin_pt = hw_margin_mm * 72 / 25.4 if hw_margin_mm >= 0.5 else 0.0
            _place_on_sheet(print_src, placed_tmp, pw_pt, ph_pt,
                            scale_idx, scale_pct, auto_orient=(orient_idx == 0),
                            physical=True, margin_pt=margin_pt,
                            pages=kept, page_progress=page_progress, progress=report)
            print_src = placed_tmp
        elif orient_idx == 0 or (scale_idx == FIXED and scale_pct != 100):
            fd, orientation_tmp = tempfile.mkstemp(suffix="_print_orientation.pdf")
            os.close(fd)
            scaled_tmps.append(orientation_tmp)
            factor = scale_pct / 100.0 if scale_idx == FIXED and not sheet else 1.0
            _scale_pages(print_src, orientation_tmp, factor,
                         orient_to=oriented if orient_idx == 0 else None,
                         pages=kept, page_progress=page_progress, progress=report)
            print_src = orientation_tmp

        gs_bin = ghostscript_binary()
        if gs_bin:
            norm_fd, norm_tmp = tempfile.mkstemp(suffix="_norm.pdf")
            os.close(norm_fd)
            report(tr("Ghostscript: Normalisierung und Skalierung…"))

            gs_cmd = [
                gs_bin, "-dBATCH", "-dNOPAUSE", "-dQUIET",
                "-sDEVICE=pdfwrite",
                "-dAutoRotatePages=/None",
                f"-dCompatibilityLevel={_GS_COMPAT}",
                "-dPDFSETTINGS=/printer",
                "-dEmbedAllFonts=true",
                "-dSubsetFonts=true",
                "-dCompressFonts=true",
                "-dDetectDuplicateImages=true",
            ]
            # Colour handling. Colour conversion used to be offered here
            # (CMYK / sRGB re-computation via pdfwrite) and was removed with
            # the Farbraum dropdown; the data always leaves this path as it
            # is. "Graustufen" deliberately does NOT convert the PDF here
            # either — it used to, and that destroyed the colour in the
            # spooled file: the job was monochrome for good, so a queue that
            # was later re-routed, or settings picked on another machine,
            # could never bring the colour back. Mono is requested as a CUPS
            # job option instead (see print-color-mode below) and the printer
            # does the conversion, exactly as Evince, Chrome and Acrobat do
            # it.
            gs_cmd += ["-sColorConversionStrategy=LeaveColorUnchanged"]

            gs_cmd += [f"-sOutputFile={norm_tmp}", print_src]
            # 240s: a whole-document colour re-conversion, not a query — the
            # slowest thing this file waits on.
            r = _normalize_pdf(gs_cmd, kept, page_progress, progress=report)
            if r.returncode == 0 and os.path.getsize(norm_tmp) > 100:
                print_src = norm_tmp
            else:
                logging.warning("GS normalization failed (rc=%d): %s",
                                r.returncode, r.stderr[:300])

        submit_pdf_to_cups(print_src, copies, color_mode, collate, duplex,
                           duplex_edge, printer_name, FIXED if fixed_sheet else scale_idx,
                           paper_key, report, paper_source=paper_source)
        return skipped

    finally:
        unlink(sub_tmp, prep_tmp, norm_tmp, *scaled_tmps)


def submit_pdf_to_cups(print_src, copies, color_mode, collate, duplex, duplex_edge,
                       printer_name, scale_idx, paper_key, report, *, paper_source=None):
    """Submit a prepared vector or bitmap PDF with the queue's job options."""
    sheet = paper_size_pt(paper_key) is not None
    report(tr("Sende an Drucker…"))
    cmd = ["lp"]
    if printer_name and printer_name not in ("lp", "none"):
        cmd += ["-d", printer_name]
    cmd += ["-n", str(copies)]

    for opt in _scaling_options(scale_idx):
        cmd += ["-o", opt]

    if sheet:
        # Prepared pages agree with the canonical media axes. Some queues
        # apply orientation-requested as another rotation (e.g. the C70).
        cmd += ["-o", "pdfAutoRotate=false", "-o", "landscape=false"]

    if duplex:
        # Emit BOTH the IPP attribute AND the PPD driver keyword.
        # Driverless/IPP queues (e.g. the Xerox) honour `sides`; the
        # EPSON/Brother-style PPD filters read the `Duplex` keyword and
        # otherwise fall back to the queue's stored default — which is
        # what made portrait backs come out tumbled (short edge) even
        # though we asked for long edge. Both values are synonyms, and
        # CUPS ignores whichever the driver doesn't understand, so
        # sending both is safe and forces the correct binding edge.
        if duplex_edge == "short":
            cmd += ["-o", "sides=two-sided-short-edge",
                    "-o", "Duplex=DuplexTumble"]
        else:
            cmd += ["-o", "sides=two-sided-long-edge",
                    "-o", "Duplex=DuplexNoTumble"]
    else:
        # Say one-sided, rather than saying nothing. Sending nothing leaves
        # the queue's own default in force, and a queue defaulted to duplex
        # — which is the usual office setting, and what `lpoptions -d
        # printer -o sides=two-sided-long-edge` leaves behind — then printed
        # both sides however the box was left. Unticking it did nothing.
        #
        # Both spellings again, for the same reason as above. GTK's print
        # dialog and Qt's CUPS plugin both send one-sided explicitly.
        cmd += ["-o", "sides=one-sided", "-o", "Duplex=None"]
    # Force the colour mode explicitly so this job overrides the
    # printer's system-wide default (e.g. a queue whose default is
    # monochrome must still print in colour when the user picks "Farbe").
    # print-color-mode is the driver-independent IPP attribute;
    # ColorModel=Gray is kept as a fallback for older PPD-only drivers.
    if color_mode == "mono":
        cmd += ["-o", "print-color-mode=monochrome",
                "-o", "ColorModel=Gray"]
    elif color_mode == "color":
        cmd += ["-o", "print-color-mode=color"]
    # "auto": send no colour option at all, so the queue's own default
    # applies and the decision can still be made downstream.

    # Collation via standard IPP multiple-document-handling attribute
    if copies > 1:
        mdc = ("separate-documents-collated-copies" if collate
               else "separate-documents-uncollated-copies")
        cmd += ["-o", f"multiple-document-handling={mdc}"]

    # Only when the operator actually chose a size. Naming one on every job
    # is how a press with SRA3 in the tray was told "media=A4" and printed
    # an A4 area on a 320x450 sheet; saying nothing lets the queue's own
    # setting stand, which is what the colour control beside it has always
    # done with "Drucker-Standard".
    # Feed axes and custom media must agree. The dialog allows entering
    # width and height in either order; the queue gets the same canonical
    # custom dimensions for either entry.
    media_name = _feed_media_name(paper_key) if sheet else ""
    if not media_name and paper_source:
        # A tray was chosen and the size was left to the printer. Sending
        # nothing lets CUPS fill in the queue's *default* size, which is
        # not what the chosen tray holds — and when the two disagree the
        # printer refuses the job outright, saying it has not got the right
        # paper. Ask what is actually loaded in that tray and say so.
        try:
            media_name = media_for_tray(printer_name, paper_source[1])
            if media_name:
                report(tr("Papier im Schacht: {p0}").format(p0=media_name))
        except Exception:
            logging.debug("could not read the loaded paper", exc_info=True)
            media_name = ""
    if media_name:
        cmd += ["-o", f"media={media_name}"]
    # The tray, under the keyword this queue actually uses — InputSlot on a
    # driver queue, media-source on a driverless one. paper_source carries
    # both, so nothing here has to guess which kind it is talking to.
    if paper_source:
        keyword, choice = paper_source
        cmd += ["-o", f"{keyword}={choice}"]
    cmd.append(print_src)

    # 60s: handing the finished file to the spooler, not doing the work —
    # `lp` returns as soon as CUPS has accepted the job.
    _begin_handoff(report)
    result = _run_reported(cmd, 60, report)
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or result.stdout.strip()
            or f"lp: exit code {result.returncode}")
