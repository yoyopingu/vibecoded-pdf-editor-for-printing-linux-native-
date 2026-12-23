"""Recover a filled text widget whose saved appearance is still blank."""

import tempfile

import pikepdf


_TEXT_SHOW = {"Tj", "'", '"'}
_PAINT = {"S", "s", "f", "F", "f*", "B", "B*", "b", "b*"}
_PASSWORD_OR_RICH_TEXT = (1 << 13) | (1 << 25)


def _filled_text(widget):
    # A separate widget inherits its type, flags and value from the field.
    # Bound the walk so a broken parent chain cannot stall the render worker.
    attrs = {}
    field = widget
    for _ in range(32):
        if not isinstance(field, pikepdf.Dictionary):
            break
        for key in ("/FT", "/Ff", "/V"):
            if key not in attrs and key in field:
                attrs[key] = field[key]
        if len(attrs) == 3:
            break
        field = field.get("/Parent")
    value = attrs.get("/V")
    return (attrs.get("/FT") == pikepdf.Name.Tx
            and not (int(attrs.get("/Ff", 0)) & _PASSWORD_OR_RICH_TEXT)
            and isinstance(value, pikepdf.String) and bool(str(value).strip()))


def _blank_text_appearance(stream):
    """Recognize empty text in a /Tx section that may have a border or fill.

    An appearance can legitimately differ from /V, for example when it
    formats a number or represents text with outlines. Leave those alone.
    """
    sections = []
    has_text_section = False
    paints_outside_text = False
    for operands, operator in pikepdf.parse_content_stream(stream):
        op = str(operator)
        if op in ("BMC", "BDC"):
            is_text = bool(operands and operands[0] == pikepdf.Name.Tx)
            sections.append(is_text)
            has_text_section |= is_text
        elif op == "EMC":
            if not sections:
                return False
            sections.pop()
        elif op in ("Do", "sh", "INLINE IMAGE"):
            return False
        elif op in _TEXT_SHOW and bytes(operands[-1]):
            return False
        elif op == "TJ" and any(isinstance(item, pikepdf.String) and bytes(item)
                                for item in operands[0]):
            return False
        elif op in _PAINT:
            if any(sections):
                return False
            paints_outside_text = True
    return not sections and (has_text_section or not paints_outside_text)


def _needs_appearance(widget):
    if (not isinstance(widget, pikepdf.Dictionary)
            or widget.get("/Subtype") != pikepdf.Name.Widget):
        return False
    try:
        if not _filled_text(widget):
            return False
        ap = widget.get("/AP")
        if not isinstance(ap, pikepdf.Dictionary):
            return False
        normal = ap.get("/N")
        return normal is None or (
            isinstance(normal, pikepdf.Stream) and _blank_text_appearance(normal))
    except (pikepdf.PdfError, IndexError, TypeError, ValueError):
        # Leave malformed appearances to the renderer. They should not
        # prevent another, well-formed widget on the same page recovering.
        return False


def repaired_form_input(source):
    """Return a seekable PDF for rendering if a stale blank /AP was found."""
    with pikepdf.open(source) as pdf:
        acro = pdf.Root.get("/AcroForm")
        if (pdf.is_encrypted or not isinstance(acro, pikepdf.Dictionary)
                or acro.get("/NeedAppearances", False) or "/XFA" in acro):
            return None
        changed = False
        for page in pdf.pages:
            annots = page.get("/Annots")
            if not isinstance(annots, pikepdf.Array):
                continue
            for widget in annots:
                if _needs_appearance(widget):
                    # PDFium's load-time fallback needs /AP itself absent.
                    # Remove the widget's reference since the dictionary can
                    # also supply other widgets with authored appearances.
                    del widget["/AP"]
                    changed = True
        if not changed:
            return None
        target = tempfile.TemporaryFile(suffix=".pdf")
        try:
            pdf.save(target)
            target.seek(0)
        except BaseException:
            target.close()
            raise
        return target
