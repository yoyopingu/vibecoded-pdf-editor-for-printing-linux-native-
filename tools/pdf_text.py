"""Replace a positioned PDF text run and keep the page's other objects.

MuPDF runs in a child process because its Python API does not support threads.
Only the edited content and its resources come back from MuPDF. The view-page
writer supplies the page boxes, annotations and AcroForm used by save and print.
"""
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from contextlib import closing
from difflib import SequenceMatcher
from functools import lru_cache
from html import escape
from itertools import groupby
from pathlib import Path
from uuid import uuid4

import pikepdf
from pypdf import PdfWriter

from tools.jobs import Progress
from tools.pagebox import register_content_source, write_view_pages


_sources = None


def run_text_edit(job, source, region=None, replacement=None, expected=None, size=None, formats=None):
    path, index, rotation = source
    with tempfile.TemporaryDirectory(prefix="folio_text_work_") as directory:
        work = Path(directory)
        (work / "request.json").write_text(json.dumps({
            "source": (os.path.abspath(path), index, rotation),
            "region": region, "replacement": replacement,
            "expected": expected, "size": size, "formats": formats,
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
            pending = tempfile.TemporaryDirectory(prefix="folio_text_pending_")
            os.replace(work / "edited.pdf", Path(pending.name) / "page.pdf")
            response["pending"] = pending
        return response


def keep_edited_page(pending, source):
    # A page can be copied to another tab, which can outlive the editing tab.
    global _sources
    if _sources is None:
        _sources = tempfile.TemporaryDirectory(prefix="folio_text_pages_")
    path = os.path.join(_sources.name, f"{uuid4().hex}.pdf")
    os.replace(os.path.join(pending.name, "page.pdf"), path)
    register_content_source(path, *source[:2])
    return path


def _normalized(text):
    # Ligatures and Arabic presentation forms are shaping choices. Put their
    # logical characters in the editor so the next layout can shape them again.
    return "".join(unicodedata.normalize("NFKC", char) if
                   0xFB00 <= ord(char) <= 0xFDFF or 0xFE70 <= ord(char) <= 0xFEFC
                   else char for char in text)


def _spans(fitz, page):
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    return page.get_text("rawdict", flags=flags)["blocks"]


def _union(fitz, boxes):
    result = fitz.Rect()
    for box in boxes:
        result |= fitz.Rect(box)
    return result


def _glyphs(blocks):
    return Counter((char["c"], *(round(value, 2) for value in char["origin"]))
                   for block in blocks for line in block.get("lines", ())
                   for span in line["spans"] for char in span["chars"]
                   if not char["c"].isspace())


def _transform(fitz, direction):
    x, y = direction
    return fitz.Matrix(x, -y, y, x, 0, 0)


def _visible_spans(fitz, page):
    # The extraction API also sees invisible OCR. Correlate with painted
    # glyphs, including stroked and translucent text, before offering a box.
    painted = {}
    for run in page.get_texttrace():
        if run["type"] not in (0, 1) or run["opacity"] <= 0:
            continue
        for _, _, origin, _ in run["chars"]:
            key = _font_key(run["font"]), *(round(value, 2) for value in origin)
            painted[key] = run
    return painted


def _style_key(span):
    return span["font"], span["size"], span["flags"], span["color"], span["opacity"]


def _text_lines(fitz, block, painted):
    for line in block.get("lines", ()):
        if line["wmode"] != 0:
            continue
        matrix = _transform(fitz, line["dir"])
        spans = []
        for span in line["spans"]:
            text = _normalized("".join(char["c"] for char in span["chars"]))
            font = _font_key(span["font"])
            run = next((painted[key] for char in span["chars"]
                        if (key := (font, *(round(v, 2) for v in char["origin"]))) in painted), None)
            if "\ufffd" in text or span.get("alpha", 255) == 0:
                continue
            # Spaces can have their own extracted span, especially in bidi text.
            if run is None and text.strip() and not span.get("char_flags", 0) & 0x18:
                continue
            opacity = run["opacity"] if run else span.get("alpha", 255) / 255
            spans.append({**span, "text": text, "opacity": opacity,
                          "local": fitz.Rect(span["bbox"]) * matrix})
        if any(span["text"].strip() for span in spans):
            yield {"box": _union(fitz, (span["bbox"] for span in spans)),
                   "local": _union(fitz, (span["local"] for span in spans)),
                   "dir": line["dir"], "spans": spans, "matrix": matrix}


def _regions(fitz, page, blocks):
    painted = _visible_spans(fitz, page)
    regions = []
    for block in blocks:
        group = []
        for line in _text_lines(fitz, block, painted):
            if group:
                previous = group[-1]
                before, after = previous["local"], line["local"]
                em = max(span["size"] for span in previous["spans"])
                # MuPDF sometimes puts columns and same-row labels in one
                # block. Only group aligned lines at ordinary leading.
                if (line["dir"] != previous["dir"] or after.y0 < before.y0 + em * .35
                        or after.y0 - before.y1 > em * .9
                        or min(after.x1, before.x1) <= max(after.x0, before.x0)
                        or min(abs(after.x0 - before.x0), abs(after.x1 - before.x1)) > em):
                    regions.append(_region(fitz, group))
                    group = []
            group.append(line)
        if group:
            regions.append(_region(fitz, group))
    _restore_logical_text(fitz, page, regions)
    return regions


def _region(fitz, lines):
    runs = []
    for line in lines:
        if runs:
            runs.append(("\n", runs[-1][1]))
        for span in line["spans"]:
            runs.append((span["text"], _style_key(span)))
    return {"text": "".join(text for text, _ in runs), "runs": runs, "lines": lines,
            "matrix": lines[0]["matrix"], "direction": lines[0]["dir"],
            "box": _union(fitz, (line["box"] for line in lines)),
            "local": _union(fitz, (line["local"] for line in lines))}


def _display_box(fitz, page, rotation, box):
    rect = box * page.rotation_matrix
    x0, x1 = rect.x0 / page.rect.width, rect.x1 / page.rect.width
    y0, y1 = rect.y0 / page.rect.height, rect.y1 / page.rect.height
    return ((x0, y0, x1, y1), (1 - y1, x0, 1 - y0, x1),
            (1 - x1, 1 - y1, 1 - x0, 1 - y0), (y0, 1 - x1, y1, 1 - x0))[rotation // 90 % 4]


def _describe(fitz, page, rotation):
    blocks = _spans(fitz, page)
    regions = _regions(fitz, page, blocks)
    faces, _ = _font_catalog()
    families = {key[0] for key in faces}
    families.update(_family(style[0]) for region in regions for _, style in region["runs"])
    return {"status": "ready", "families": sorted(families, key=str.casefold), "regions": [
        {"text": region["text"], "box": _display_box(fitz, page, rotation, region["box"]),
         "lines": [_display_box(fitz, page, rotation, line["box"]) for line in region["lines"]],
         "runs": [(text, _family(style[0]), bool(style[2] & 16), bool(style[2] & 2))
                  for text, style in region["runs"]],
         "details": [(style[1], style[3]) for _, style in region["runs"]],
         "font": region["runs"][0][1][0], "size": region["runs"][0][1][1]}
        for region in regions]}


def _restore_logical_text(fitz, page, regions):
    # A tagged Story form can map several logical characters to one glyph.
    # MuPDF's geometry is useful in that case, but its extraction can repeat
    # part of the cluster. Recover the exact edit from that form's PDF text.
    forms = {xref: (parent, bounds) for xref, _, parent, bounds in page.get_xobjects()}
    doc = page.parent
    for form in forms:
        kind, text = doc.xref_get_key(form, "FolioLogicalText")
        if kind != "string":
            continue
        top = form
        for _ in range(32):
            parent, bounds = forms[top]
            if not parent:
                box = fitz.Rect(bounds) * page.transformation_matrix
                matches = [region for region in regions if box.contains(region["box"])]
                if len(matches) == 1:
                    region = matches[0]
                    region["text"] = text
                    region["runs"] = [(text, region["runs"][0][1])]
                    region["logical_form"] = form
                break
            if parent not in forms:
                break
            top = parent


def _without_annotations(page):
    doc = page.parent
    doc.xref_set_key(page.xref, "Annots", "null")
    return doc.reload_page(page)


def _style_replacement(region, replacement):
    text = region["text"]
    styles = [style for run, style in region["runs"] for _ in run]
    chunks = []
    for tag, start, end, a, b in SequenceMatcher(None, text, replacement).get_opcodes():
        if tag == "equal":
            chunks.extend(zip(replacement[a:b], styles[start:end]))
        elif tag in ("replace", "insert"):
            style = styles[min(start, len(styles) - 1)]
            chunks.extend((char, style) for char in replacement[a:b])
    return [("".join(char for char, _ in chunk), style)
            for style, chunk in groupby(chunks, key=lambda pair: pair[1])]


def _font_key(name):
    return "".join(c for c in name.split("+", 1)[-1].lower() if c.isalnum())


def _embeddable_font(data):
    # This editor subsets its replacement fonts. Do not copy installed fonts
    # whose OpenType flags prohibit embedding or subsetting.
    if data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true") or len(data) < 12:
        return False
    count = struct.unpack_from(">H", data, 4)[0]
    if 12 + count * 16 > len(data):
        return False
    for tag, _, offset, length in struct.iter_unpack(">4sIII", data[12:12 + count * 16]):
        if tag == b"OS/2":
            return (length >= 10 and offset + 10 <= len(data)
                    and not struct.unpack_from(">H", data, offset + 8)[0] & 0x0302)
    return True


@lru_cache(maxsize=1)
def _font_catalog():
    # Keep the picker and the writer on the same set of real faces. Fontconfig
    # matching alone silently substitutes another family or synthesizes bold.
    faces = {}
    names = {}
    for family, regular in (("Helvetica", "helv"), ("Times", "tiro"), ("Courier", "cour")):
        prefix = regular[:2]
        faces[family, False, False] = regular
        faces[family, True, False] = prefix + "bo"
        faces[family, False, True] = prefix + "it"
        faces[family, True, True] = prefix + "bi"
    try:
        result = subprocess.run(
            ["fc-list", "-f", "%{family[0]}|%{postscriptname}|%{weight}|%{slant}|%{width}|%{index}|%{file}\n"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=4, check=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return faces, names
    for line in sorted(result.stdout.splitlines()):
        fields = line.split("|")
        if len(fields) != 7:
            continue
        family, name, weight, slant, width, index, path = fields
        # A collection or named variable instance cannot be embedded by
        # passing the entire file to Story as a single face.
        if index != "0" or not path.lower().endswith((".ttf", ".otf")) or not family:
            continue
        if name:
            names[_font_key(name)] = family, Path(path)
        if width == "100" and weight in ("80", "200") and slant in ("0", "100", "110"):
            faces.setdefault((family, weight == "200", slant != "0"), Path(path))
    return faces, names


def _family(name):
    _, names = _font_catalog()
    if match := names.get(_font_key(name)):
        return match[0]
    base = name.split("+", 1)[-1]
    # Story embeds the standard PDF families under their Nimbus names.
    if base == "Times-Roman":
        return "Times"
    for suffix in ("Bold Italic", "Bold Ital", "Bold Oblique", "BoldItalic", "BoldOblique",
                   "Regular", "Bold", "Italic", "Oblique"):
        if base.endswith(("-" + suffix, " " + suffix)):
            base = base[:-len(suffix) - 1]
            break
    return {"Nimbus Sans": "Helvetica", "Nimbus Roman": "Times",
            "Nimbus Mono PS": "Courier"}.get(base, base)


def _read_face(path):
    try:
        return path.read_bytes(), path.suffix.lower().lstrip(".")
    except OSError:
        return b"", ""


def _formatted_runs(region, formats):
    for text, index, family, bold, italic, *details in formats:
        name, size, flags, color, opacity = region["runs"][index][1]
        if details:
            size, color = details
        new_flags = (flags & ~18) | (16 if bold else 0) | (2 if italic else 0)
        if new_flags != flags or family != _family(name):
            # A requested face must never reuse the old embedded font merely
            # because it has the right glyphs.
            name = (family, bold, italic)
        yield text, (name, size, new_flags, color, opacity)


def _matching_font(fitz, page, name, xref, required):
    def usable(data, ext):
        if not data or not (ext == "cff" or _embeddable_font(data)):
            return False
        try:
            font = fitz.Font(fontbuffer=data)
            return all(font.has_glyph(char) for char in required)
        except (ValueError, RuntimeError):
            return False

    if xref:
        _, ext, _, data = page.parent.extract_font(xref)
        if usable(data, ext):
            return data, ext
    _, names = _font_catalog()
    match = names.get(_font_key(name))
    data, ext = _read_face(match[1]) if match else (b"", "")
    return (data, ext) if usable(data, ext) else (b"", "")


def _selected_face(fitz, page, fonts, regions, key, required):
    faces, _ = _font_catalog()
    face = faces.get(key)
    if isinstance(face, Path):
        data, ext = _read_face(face)
        if _embeddable_font(data):
            return data, ext
    elif face:
        return fitz.Font(face).buffer, "cff"
    # A document can supply its own bold or italic sibling even when that
    # family is absent on this computer. Subsets must cover the entire run.
    for region in regions:
        for _, (name, _, flags, _, _) in region["runs"]:
            if (_family(name), bool(flags & 16), bool(flags & 2)) == key:
                xref = fonts.get(_font_key(name))
                data, ext = _matching_font(fitz, page, name, xref, required)
                if data:
                    return data, ext
    return b"", ""


def _css_text(fitz, page, regions, styled, scale):
    archive = fitz.Archive()
    fonts = {_font_key(entry[3]): entry[0] for entry in page.get_fonts()}
    css = ["body, div { margin:0; padding:0; white-space:pre-wrap; }"]
    html = []
    families = {}
    for text, style in styled:
        name, size, flags, color, _opacity = style
        if style not in families:
            families[style] = ("monospace" if flags & 8 else "serif" if flags & 4 else "sans-serif")
            required = {ord(char) for run, key in styled if key == style for char in run
                        if not char.isspace() and unicodedata.category(char) != "Cf"}
            if isinstance(name, tuple):
                data, ext = _selected_face(fitz, page, fonts, regions, name, required)
                if not data:
                    return None
            else:
                xref = fonts.get(_font_key(name))
                data, ext = _matching_font(fitz, page, name, xref, required)
                # CSS serif can resolve to Charis when the source was Times.
                # Preserve the standard PDF family on unrelated style edits.
                if not data and _family(name) in ("Times", "Courier", "Helvetica"):
                    key = (_family(name), bool(flags & 16), bool(flags & 2))
                    data, ext = _selected_face(fitz, page, fonts, regions, key, required)
            if data:
                family = f"copyfont{len(families)}"
                filename = f"{family}.{ext}"
                archive.add((data, filename))
                css.append(f"@font-face {{font-family:{family};src:url({filename});"
                           f"font-style:{'italic' if flags & 2 else 'normal'};"
                           f"font-weight:{'bold' if flags & 16 else 'normal'};}}")
                families[style] = family
        weight = "bold" if flags & 16 else "normal"
        slant = "italic" if flags & 2 else "normal"
        face = families[style]
        # Indicate formatting in markup, escaping all user-supplied content.
        fragment = escape(text).replace("\n", "<br>").replace("\t", "    ")
        html.append(f'<span style="font-family:{face};font-size:{size * scale}pt;'
                    f'font-weight:{weight};font-style:{slant};color:#{color:06x}">{fragment}</span>')
    return "<div dir=\"auto\">" + "".join(html) + "</div>", " ".join(css), archive


def _reading_direction(text):
    for char in text:
        direction = unicodedata.bidirectional(char)
        if direction in ("L", "R", "AL"):
            return direction in ("R", "AL")
    return False


def _layout_area(fitz, page, region, regions, obstacles):
    matrix = region["matrix"]
    box = region["local"]
    visible = (page.rect * page.derotation_matrix) * matrix
    font_size = region["runs"][0][1][1]
    widest = max(line["local"].width for line in region["lines"])
    # A paragraph reflows within its column. A standalone line can grow into
    # free space. Neighbours on either side constrain that expansion.
    left = box.x0
    right = visible.x1 if len(region["lines"]) == 1 else box.x1 + max(2, widest * .025)
    bottom = visible.y1
    right_to_left = _reading_direction(region["text"])
    if right_to_left:
        left = visible.x0 if len(region["lines"]) == 1 else max(visible.x0, box.x0 - 2)
        right = box.x1
    neighbours = [other["box"] * matrix for other in regions if other is not region]
    neighbours.extend(bounds * matrix for bounds in obstacles if not bounds.intersects(region["box"]))
    for rect in neighbours:
        if min(rect.y1, box.y1) > max(rect.y0, box.y0):
            if rect.x0 >= box.x1 - .1:
                right = min(right, max(box.x1, rect.x0 - font_size * .25))
            if rect.x1 <= box.x0 + .1:
                left = max(left, min(box.x0, rect.x1 + font_size * .25))
    for rect in neighbours:
        if rect.y0 >= box.y1 - .1 and min(rect.x1, right) > max(rect.x0, left):
            bottom = min(bottom, max(box.y1, rect.y0 - font_size * .12))
    return fitz.Rect(left, box.y0, right, bottom)


def _replacement_art(fitz, page, region, regions, replacement, art, obstacles, size, formats):
    if not replacement.strip():
        return None, "edited"
    area = _layout_area(fitz, page, region, regions, obstacles)
    spans = region["lines"][0]["spans"]
    first = spans[0]
    origin = fitz.Point(first["origin"]) * region["matrix"]
    styled = (list(_formatted_runs(region, formats)) if formats is not None
              else _style_replacement(region, replacement))
    # Story applies opacity to the whole insertion, not individual spans.
    # Replacing mixed-opacity text would silently change its appearance.
    opacities = {style[4] for text, style in styled if text.strip()}
    if len(opacities) > 1:
        return None, "unsupported"
    em = size or styled[0][1][1]
    font_scale = size / first["size"] if size else 1.
    if area.width <= 1 or area.height <= 1:
        return None, "too-long"
    # Pad the scratch sheet so descenders, swashes and marks can be measured
    # before the output is placed at the original baseline.
    padding = max(em * 2, 10)
    scratch = art.new_page(width=area.width + padding * 2, height=area.height + padding * 2)
    markup = _css_text(fitz, page, regions, styled, font_scale)
    if markup is None:
        return None, "face"
    html, css, archive = markup
    leading = 1.15
    if len(region["lines"]) > 1:
        next_origin = fitz.Point(region["lines"][1]["spans"][0]["origin"]) * region["matrix"]
        leading = max(.9, min(2, (next_origin.y - origin.y) / first["size"]))
    align = "right" if _reading_direction(region["text"]) else "left"
    css += f" body {{line-height:{leading};font-size:{em}pt;}} div {{text-align:{align};}}"
    spare, _ = scratch.insert_htmlbox(
        (padding, padding, padding + area.width, padding + area.height),
        html, css=css, archive=archive, scale_low=1, opacity=opacities.pop())
    if spare < 0:
        return None, "too-long"
    traces = scratch.get_texttrace()
    if not traces or any(gid == 0 for run in traces for _, gid, _, _ in run["chars"]):
        return None, "characters"
    glyph_box = _union(fitz, (run["bbox"] for run in traces))
    baseline = traces[0]["chars"][0][2][1]
    left = area.x0 - padding
    was_rtl = _reading_direction(region["text"])
    if was_rtl != _reading_direction(replacement):
        # A change of writing direction changes shaping and alignment in
        # Story. Keep the original box's anchored edge on the page.
        left = area.x1 - glyph_box.x1 if was_rtl else area.x0 - glyph_box.x0
    offset = fitz.Point(left, origin.y - baseline)
    placed = glyph_box + (offset.x, offset.y, offset.x, offset.y)
    on_page = placed * ~region["matrix"]
    visible = page.rect * page.derotation_matrix
    if not (visible + (-.6, -.6, .6, .6)).contains(on_page):
        return None, "too-long"
    # Rendering lines can have different vertical font metrics. Refuse actual
    # overlap with neighbouring text after shaping, before removing anything.
    for other in regions:
        if other is not region:
            for line in other["lines"]:
                overlap = placed & (line["box"] * region["matrix"])
                if overlap.width > .6 and overlap.height > .6:
                    return None, "too-long"
    bleed = max(2, em * .3)
    clip = (glyph_box + (-bleed, -bleed, bleed, bleed)) & scratch.rect
    destination = (clip + (offset.x, offset.y, offset.x, offset.y)) * ~region["matrix"]
    angle = -math.degrees(math.atan2(region["direction"][1], region["direction"][0]))
    _mark_shaped_text(scratch, replacement)
    return (destination, angle, clip), "edited"


def _mark_shaped_text(scratch, text):
    collapsed = "".join(text.split())
    extracted = "".join(_normalized(scratch.get_text()).split())
    if extracted == collapsed:
        return
    # HarfBuzz can map a cluster onto glyph IDs without Unicode assignments.
    # Put the logical text on the innermost Story form so readers can copy it.
    children = [xref for xref, _, invoker, _ in scratch.get_xobjects() if invoker]
    if len(children) == 1:
        (xref,) = children
        doc = scratch.parent
        actual = text.encode("utf-16-be").hex().encode("ascii")
        stream = doc.xref_stream(xref)
        doc.update_stream(xref, b"/Span << /ActualText <FEFF" + actual + b"> >> BDC\n"
                          + stream + b"\nEMC")
        doc.xref_set_key(xref, "FolioLogicalText", "<FEFF" + actual.decode("ascii") + ">")


def _remove_region(fitz, page, region, blocks):
    removed = [{"lines": [{"spans": line["spans"]} for line in region["lines"]]}]
    expected = _glyphs(blocks) - _glyphs(removed)
    if "logical_form" in region:
        # This form contains only replacement text we wrote. Clearing it
        # also clears cluster glyphs that do not have individual text boxes.
        doc = page.parent
        art = [entry for entry in page.get_bboxlog() if not entry[0].endswith("-text")]
        doc.update_stream(region["logical_form"], b"")
        page = doc.reload_page(page)
        if [entry for entry in page.get_bboxlog() if not entry[0].endswith("-text")] != art:
            return None
        return page if _glyphs(_spans(fitz, page)) == expected else None
    for line in region["lines"]:
        for span in line["spans"]:
            # A thin band through each glyph is enough. Tall character boxes
            # can overlap text on adjacent baselines, even on a clean page.
            for char in span["chars"]:
                box = fitz.Rect(char["bbox"])
                if box.is_empty:
                    continue
                inset_x, inset_y = box.width * .35, box.height * .35
                area = box + (inset_x, inset_y, -inset_x, -inset_y)
                page.add_redact_annot(area, fill=False, cross_out=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                          graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)
    return page if _glyphs(_spans(fitz, page)) == expected else None


def _edit(fitz, work, request):
    path, index, rotation = request["source"]
    replacement = request["replacement"]
    if replacement is None:
        with fitz.open(path) as doc:
            page = doc[index]
            rotation += page.rotation
            page.set_rotation(0)
            return _describe(fitz, _without_annotations(page), rotation)

    selected = request["region"]
    expected = request["expected"]
    snapshot = work / "source.pdf"
    with closing(PdfWriter()) as writer:
        if not write_view_pages(writer, [(path, index)], require_all=False):
            return {"status": "unsupported"}
        writer.write(snapshot)
    content = work / "content.pdf"
    with fitz.open(snapshot) as doc, fitz.open() as art:
        page = doc[0]
        # Placement uses the unrotated CropBox. On a turned page MuPDF's
        # form placement matrix can omit the CropBox offset. Only the edited
        # streams travel back, so the real page keeps its original /Rotate.
        page.set_rotation(0)
        obstacles = [fitz.Rect(bbox) for kind, bbox in page.get_bboxlog()
                     if kind in ("fill-image", "fill-shade", "fill-path", "stroke-path")]
        obstacles.extend(widget.rect for widget in page.widgets())
        # Work on content only. Applying redactions otherwise also acts on
        # existing redaction annotations and intersecting links.
        page = _without_annotations(page)
        blocks = _spans(fitz, page)
        regions = _regions(fitz, page, blocks)
        if not (0 <= selected < len(regions)) or regions[selected]["text"] != expected:
            return {"status": "unsupported"}
        region = regions[selected]
        shape, status = _replacement_art(fitz, page, region, regions, replacement,
                                         art, obstacles, request["size"], request["formats"])
        if status != "edited":
            return {"status": status}
        page = _remove_region(fitz, page, region, blocks)
        if page is None:
            return {"status": "unsupported"}
        if shape is not None:
            destination, angle, clip = shape
            art.subset_fonts()
            page.show_pdf_page(destination, art, 0, rotate=angle, clip=clip)
        doc.save(content)
    with pikepdf.open(snapshot) as target, pikepdf.open(content) as edited:
        source_page = edited.pages[0]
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
