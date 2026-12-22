"""Replace a positioned PDF text run and keep the page's other objects.

MuPDF runs in a child process because its Python API does not support threads.
Only the edited content and its resources come back from MuPDF. The view-page
writer supplies the page boxes, annotations and AcroForm used by save and print.
"""
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path
from uuid import uuid4

import pikepdf
from pypdf import PdfWriter

from tools.jobs import Progress
from tools.pagebox import write_view_pages


_sources = None


def run_text_edit(job, source, fractions, replacement=None, expected=None):
    path, index, rotation = source
    with tempfile.TemporaryDirectory(prefix="copyshop_text_work_") as directory:
        work = Path(directory)
        (work / "request.json").write_text(json.dumps({
            "source": (os.path.abspath(path), index, rotation),
            "point": fractions, "replacement": replacement,
            "expected": expected,
        }), encoding="utf-8")
        report = Progress(job)
        result = report.run([sys.executable, "-m", "tools.pdf_text", directory],
                            cwd=Path(__file__).resolve().parents[1], timeout=60)
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace").strip())
        report.check()
        response = json.loads(result.stdout)
        if response["status"] == "edited":
            # Keep ownership with the result until the GUI accepts the edit.
            pending = tempfile.TemporaryDirectory(prefix="copyshop_text_pending_")
            os.replace(work / "edited.pdf", Path(pending.name) / "page.pdf")
            response["pending"] = pending
        return response


def keep_edited_page(pending):
    # A page can be copied to another tab, which can outlive the editing tab.
    global _sources
    if _sources is None:
        _sources = tempfile.TemporaryDirectory(prefix="copyshop_text_pages_")
    path = os.path.join(_sources.name, f"{uuid4().hex}.pdf")
    os.replace(os.path.join(pending.name, "page.pdf"), path)
    return path


def _spans(fitz, page):
    data = page.get_text("rawdict", flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)
    return [(line, span) for block in data["blocks"]
            for line in block.get("lines", ()) for span in line["spans"]]


def _hit(fitz, page, rotation, fractions):
    x, y = fractions
    x, y = ((x, y), (y, 1 - x), (1 - x, 1 - y), (1 - y, x))[rotation // 90 % 4]
    point = fitz.Point(x * page.rect.width, y * page.rect.height) * page.derotation_matrix
    spans = _spans(fitz, page)
    hits = [(line, span) for line, span in spans
            if any(not char["c"].isspace() and point in fitz.Rect(char["bbox"])
                   for char in span["chars"])]
    if len(hits) != 1:
        return ("unsupported" if hits else "no-text"), None, spans
    line, span = hits[0]
    text = "".join(char["c"] for char in span["chars"])
    # The editor positions straight, solid left-to-right text on its baseline.
    if (line["wmode"] != 0 or line["dir"][0] < .9999 or abs(line["dir"][1]) > .001
            or not _simple_text(text)):
        return "unsupported", None, spans
    # A visible fill trace also excludes the hidden OCR layer of a scan.
    origin = fitz.Point(span["origin"])
    trace = next((item for item in page.get_texttrace()
                  if item["type"] == 0 and item["opacity"] == 1
                  and any(abs(fitz.Point(char[2]) - origin) < .02 for char in item["chars"])), None)
    if trace is None:
        return "unsupported", None, spans
    span["fill"] = trace["color"]
    return text, span, spans


def _simple_text(text):
    # The PDF base fonts provide Western European glyphs with WinAnsi encoding.
    try:
        text.encode("cp1252")
    except UnicodeEncodeError:
        return False
    return all(char.isprintable() for char in text)


def _glyphs(spans):
    # Synthetic spaces may be added or dropped when surrounding text changes.
    return Counter((char["c"], *(round(value, 2) for value in char["origin"]))
                   for _, span in spans for char in span["chars"] if not char["c"].isspace())


def _base_font(span):
    flags = span["flags"]
    style = (2 if flags & 16 else 0) + (1 if flags & 2 else 0)
    if flags & 8:
        return ("cour", "coit", "cobo", "cobi")[style]
    if flags & 4:
        return ("tiro", "tiit", "tibo", "tibi")[style]
    return ("helv", "heit", "hebo", "hebi")[style]


def _replace(fitz, page, span, spans, text):
    if not _simple_text(text):
        return "characters"
    box = fitz.Rect(span["bbox"])
    origin = fitz.Point(span["origin"])
    font = _base_font(span)
    size = span["size"]
    width = fitz.get_text_length(text, fontname=font, fontsize=size)
    # Allow a wider correction up to the nearest text on its right. Keep a
    # modest amount of fitting for small metric differences in the substitute.
    limit = (page.rect * page.derotation_matrix).x1
    for _, other in spans:
        if other is span:
            continue
        neighbour = fitz.Rect(other["bbox"])
        if neighbour.x0 >= box.x1 - .01 and min(box.y1, neighbour.y1) > max(box.y0, neighbour.y0):
            limit = min(limit, max(box.x1, neighbour.x0 - size * .2))
    scale = min(1., (limit - origin.x) / width) if width else 1.
    if scale < .85:
        return "too-long"

    expected = _glyphs(spans) - _glyphs([(None, span)])
    # Keep vector art and images, and use no fill so backgrounds stay visible.
    page.add_redact_annot(box + (.01, .01, -.01, -.01), fill=False, cross_out=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                          graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)
    if _glyphs(_spans(fitz, page)) != expected:
        return "unsupported"
    if text:
        page.insert_text(origin, text, fontsize=size, fontname=font, color=span["fill"],
                         morph=(origin, fitz.Matrix(scale, 1)))
        inserted = _glyphs(_spans(fitz, page)) - expected
        if Counter(key[0] for key in inserted.elements()) != Counter(c for c in text if not c.isspace()):
            return "unsupported"
    return "edited"


def _edit(fitz, work, request):
    path, index, rotation = request["source"]
    replacement = request["replacement"]
    point = request["point"]
    if replacement is None:
        with fitz.open(path) as doc:
            text, span, _ = _hit(fitz, doc[index], rotation, point)
            return {"status": "found", "text": text} if span else {"status": text}

    snapshot = work / "source.pdf"
    with PdfWriter() as writer:
        if not write_view_pages(writer, [(path, index)]):
            return {"status": "unsupported"}
        writer.write(snapshot)
    content = work / "content.pdf"
    with fitz.open(snapshot) as doc:
        page = doc[0]
        # Work on content only. Applying redactions otherwise also acts on
        # existing redaction annotations and intersecting links.
        doc.xref_set_key(page.xref, "Annots", "null")
        page = doc.reload_page(page)
        text, span, spans = _hit(fitz, page, rotation, point)
        if span is None or text != request["expected"]:
            return {"status": "unsupported"}
        status = _replace(fitz, page, span, spans, replacement)
        if status != "edited":
            return {"status": status}
        doc.save(content)
    with pikepdf.open(snapshot) as target, pikepdf.open(content) as edited:
        source_page = edited.pages[0]
        # Copy the two entries together so shared resource references stay shared.
        parts = edited.make_indirect(pikepdf.Dictionary(
            Contents=source_page.Contents, Resources=source_page.Resources))
        parts = target.copy_foreign(parts)
        target.pages[0].Contents = parts.Contents
        target.pages[0].Resources = parts.Resources
        target.save(work / "edited.pdf")
    return {"status": "edited"}


def _main(directory):
    try:
        import pymupdf
    except ImportError:
        return {"status": "missing"}
    pymupdf.TOOLS.set_small_glyph_heights(True)
    work = Path(directory)
    return _edit(pymupdf, work, json.loads((work / "request.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    print(json.dumps(_main(sys.argv[1])))
