"""
A whole page, as one image, plus the arithmetic of how big to make it.

_render_image is the simple path — give me this page at this
width — used for thumbnails and for anything that just needs a picture. Deep
zoom does not come through here; it renders only the visible window, in
tools/render/region.py.

MAX_RENDER_PX is where the two meet: past it a whole-page bitmap is too large to
be worth building, and the viewer switches to window rendering. _good_enough
decides when an image already in hand can be scaled instead of re-rendered —
shrinking a finer render is supersampling and looks the same, enlarging a
coarser one does not.
"""
from PyQt6.QtGui import QPixmap, QImage, QColor, QPainter
from tools.theme import _TV
from tools.render.placeholder import paint_page_number
from tools.render.raster import render_window
from tools.render.region import page_px_size, page_size_pt


# Ceiling on either pixel dimension of one full-page render. A page is rendered
# as a single bitmap, so without this a deep zoom asks pdfium for a gigapixel
# image and the app stalls or runs out of memory.
#
# It is no longer a cap on quality. Past it the viewer stops rendering the page
# in one piece and renders only the window on screen instead (see
# tools/render/region.py and SinglePageView._show_region), at the exact scale,
# however far in the user has zoomed. So this is the point where the strategy
# changes, not a ceiling: below it a whole-page render is simpler and can be
# cached and pre-rendered for page flipping; above it, it would be gigabytes.
MAX_RENDER_PX = 4000

_SCALE_EPS = 0.01


def _good_enough(cached_scale, wanted_scale):
    """May a render made at `cached_scale` stand as the final image at
    `wanted_scale`, or must the page be rendered again?

    Only when it does not have to be enlarged. Shrinking a render made at a
    higher scale is supersampling — the result is as sharp as a fresh render and
    often smoother, because it averages several rendered pixels into each screen
    pixel. Enlarging is the opposite: Qt has to invent the pixels, and that is
    the blur this rule exists to keep off the screen.

    So zooming out reuses what is already rendered and costs nothing, while
    zooming in past what has been rendered triggers a real render. An earlier
    rule reused anything within 1.45x, which meant enlarging by up to 45% and
    left the page visibly soft; the rule after that re-rendered for any change
    at all, including shrinking, and made zooming out on a complex page as
    expensive as zooming in for no gain in what you see.
    """
    if cached_scale <= 0 or wanted_scale <= 0:
        return False
    return cached_scale >= wanted_scale * (1.0 - _SCALE_EPS)


def pil_to_qimage(pil) -> QImage:
    """Convert a PIL image to a QImage that owns its pixels. Any thread.

    Straight from the pixels, not through an encoded copy: Qt's image reader
    refuses anything over 256 MB and answers with a null image, so an A3 page
    at 600 dpi was drawn as nothing and printed as a blank sheet.
    """
    if pil.mode == "L":
        fmt, channels = QImage.Format.Format_Grayscale8, 1
    elif pil.mode == "RGB":
        fmt, channels = QImage.Format.Format_RGB888, 3
    else:
        pil, fmt, channels = pil.convert("RGBA"), QImage.Format.Format_RGBA8888, 4
    data = pil.tobytes()
    image = QImage(data, pil.width, pil.height, pil.width * channels, fmt).copy()
    if image.isNull():
        raise MemoryError(f"no memory for a {pil.width} × {pil.height} image")
    return image


def pil_to_qpixmap(pil) -> QPixmap:
    """Convert a PIL image to a QPixmap. GUI thread only (QPixmap must not be
    created off the main thread)."""
    return QPixmap.fromImage(pil_to_qimage(pil))


def _error_placeholder(page_index, width):
    """Make a numbered stand-in without treating it as rendered page content."""
    img = QImage(max(1, int(width)), max(1, int(width * 1.414)),
                 QImage.Format.Format_RGB32)
    img.fill(QColor(_TV['placeholder']))
    painter = QPainter(img)
    paint_page_number(painter, img.rect(), page_index)
    painter.end()
    return img


def _render_image(pdf_path, page_index, width, rotation=0, should_cancel=None,
                  *, placeholder=True):
    """Render a whole PDF page to a QImage `width` pixels across (before
    rotation). Safe to call from background threads.

    Returns a placeholder rather than None when the page cannot be rendered:
    callers put the result straight into a label. A cancelled render is the one
    case that comes back None, because nobody is waiting for it. Callers that
    cache successful renders can disable the placeholder and handle failure
    separately, so a transient failure does not become a permanent cache hit.
    """
    try:
        w_pt, h_pt = page_size_pt(pdf_path, page_index)
        scale = width / w_pt
        px_w, px_h = page_px_size(w_pt, h_pt, scale, rotation)
        img = render_window(pdf_path, page_index, px_w, px_h,
                            rotation=rotation, should_cancel=should_cancel)
        if img is not None:
            return img
        if should_cancel is not None and should_cancel():
            return None
        raise RuntimeError("render failed")
    except Exception:
        return _error_placeholder(page_index, width) if placeholder else None

