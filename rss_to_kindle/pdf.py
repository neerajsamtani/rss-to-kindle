"""Reflow PDF documents, including OCR'd scans, into Kindle-friendly article HTML.

Kindle shows emailed PDFs as fixed pages, which is hard to read for letter-sized papers on
a six-inch screen. This module rebuilds the reading order from the text layer: lines are
grouped into paragraphs, headings, list items, quotes, and centered blocks using their
geometry, while figures and centered equations are cropped from a page rendering so they
look exactly as they do in the PDF.
"""

import ctypes
import hashlib
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from html import escape
from io import BytesIO
from urllib.parse import unquote, urlsplit

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, ImageDraw

from .extractor import Article, EmptyArticleError

MAX_PDF_PAGES = 400
COVER_HEIGHT = 1600
FIGURE_SCALE = 150 / 72
FIGURE_MAX_WIDTH = 1200
DETECT_CELL = 6  # points per grid cell when searching for figure ink

STRONG_BULLET_RE = re.compile(r"^[•◦▪▫●○■□‣⁃∙·]\s")
WEAK_BULLET_RE = re.compile(r"^(?:[*–—-]|\(?\d{1,2}\)|\(?[a-z]\))\s")
NUMBERED_HEADING_RE = re.compile(r"^(?P<num>\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+(?P<rest>\S.*)$")
PAGE_NUMBER_RE = re.compile(
    r"^[-–—\s]*(?:page\s+)?(?:\d{1,4}|[ivxlc]{1,6})(?:\s+of\s+\d+)?[-–—\s]*$", re.I
)
TERMINAL_PUNCTUATION = ".,;:!?"
MINOR_WORDS = {
    "about",
    "above",
    "across",
    "after",
    "against",
    "along",
    "among",
    "around",
    "before",
    "behind",
    "below",
    "beneath",
    "beside",
    "between",
    "beyond",
    "during",
    "from",
    "into",
    "like",
    "near",
    "onto",
    "over",
    "past",
    "since",
    "than",
    "that",
    "then",
    "through",
    "toward",
    "towards",
    "under",
    "until",
    "upon",
    "versus",
    "when",
    "with",
    "within",
    "without",
}
NOISE_TOKENS = {"·", "'", "`", ",", ".", "‘", "’", "„"}
LIGATURES = str.maketrans(
    {
        "ﬀ": "ff",
        "ﬁ": "fi",
        "ﬂ": "fl",
        "ﬃ": "ffi",
        "ﬄ": "ffl",
        "ﬅ": "st",
        "\u2010": "-",
        "\u2011": "-",
    }
)
MATH_CHARS = set("=+×÷Σ∑∫√≤≥≠≈∞∂∏^")
# pdfium reports a hyphen that only exists because a word wrapped as one of these markers.
SOFT_HYPHENS = {0x02, 0xAD, 0xFFFE}
SOFT_HYPHEN = "­"
FONT_ITALIC_FLAG = 1 << 6
FONT_BOLD_FLAG = 1 << 18


class PdfExtractionError(EmptyArticleError):
    """The PDF could not be read or reflowed."""


@dataclass
class _Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    size: float
    italic: bool
    bold: bool


@dataclass
class _Line:
    page: int
    words: list[_Word]
    x0: float
    x1: float
    top: float
    bottom: float
    # Margins of the column (or page) that contains the line, in page coordinates.
    left: float = 0.0
    right: float = 0.0
    figure: str | None = None  # image filename when this item is a figure

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words).replace(SOFT_HYPHEN, "-")

    @property
    def size(self) -> float:
        sizes = Counter(round(w.size * 2) / 2 for w in self.words for _ in w.text)
        return sizes.most_common(1)[0][0] if sizes else 0.0

    @property
    def center(self) -> float:
        return (self.x0 + self.x1) / 2


@dataclass
class _Block:
    kind: str  # p, heading, li, quote, center, figure
    lines: list[_Line] = field(default_factory=list)
    level: int = 0
    first_x0: float = 0.0  # offset from the column's left margin
    cont_x0: float | None = None

    @property
    def text(self) -> str:
        return " ".join(line.text for line in self.lines)


@dataclass
class _Page:
    index: int
    width: float
    height: float
    lines: list[_Line]
    dots: list[tuple[float, float, float, float]] = field(default_factory=list)


def _line_from_words(page: int, words: list[_Word]) -> _Line:
    return _Line(
        page=page,
        words=words,
        x0=min(w.x0 for w in words),
        x1=max(w.x1 for w in words),
        top=min(w.top for w in words),
        bottom=max(w.bottom for w in words),
    )


def _font_info(textpage, index: int, buffer) -> tuple[bool, bool]:
    flags = ctypes.c_int()
    pdfium_c.FPDFText_GetFontInfo(textpage, index, buffer, len(buffer), ctypes.byref(flags))
    name = buffer.value.decode("latin-1", "replace").lower().split("+", 1)[-1]
    italic = bool(flags.value & FONT_ITALIC_FLAG) or any(
        token in name for token in ("italic", "oblique")
    )
    bold = (
        bool(flags.value & FONT_BOLD_FLAG)
        or pdfium_c.FPDFText_GetFontWeight(textpage, index) >= 600
        or any(token in name for token in ("bold", "black", "heavy", "semibold", "demi"))
    )
    return italic, bold


def _page_words(page) -> list[_Word]:
    """Read words with geometry and font style from a pdfium page, in top-left coordinates."""
    textpage = page.get_textpage()
    left, _, _, top = page.get_cropbox()
    buffer = ctypes.create_string_buffer(256)
    matrix = pdfium_c.FS_MATRIX()
    words: list[_Word] = []
    chars: list[str] = []
    box: list[float] = []
    style: tuple[bool, bool, float] | None = None

    def flush(soft_hyphen: bool = False) -> None:
        nonlocal chars, box, style
        text = "".join(chars).translate(LIGATURES).strip()
        if text and style is not None:
            words.append(
                _Word(
                    text + (SOFT_HYPHEN if soft_hyphen else ""),
                    box[0],
                    box[1],
                    box[2],
                    box[3],
                    style[2],
                    style[0],
                    style[1],
                )
            )
        chars, box, style = [], [], None

    for index in range(textpage.count_chars()):
        code = pdfium_c.FPDFText_GetUnicode(textpage, index)
        if code in SOFT_HYPHENS:
            flush(soft_hyphen=True)
            continue
        char = chr(code)
        if char.isspace() or code == 0:
            flush()
            continue
        x0, y0, x1, y1 = textpage.get_charbox(index, loose=True)
        pdfium_c.FPDFText_GetMatrix(textpage, index, ctypes.byref(matrix))
        scale = (matrix.c**2 + matrix.d**2) ** 0.5 or 1.0
        size = pdfium_c.FPDFText_GetFontSize(textpage, index) * scale
        italic, bold = _font_info(textpage, index, buffer)
        char_top, char_bottom = top - y1, top - y0
        x0, x1 = x0 - left, x1 - left
        if chars and (
            x0 - box[1] > 0.3 * size
            or x0 < box[0] - 0.5 * size
            or abs(char_top - box[2]) > 0.6 * size
            or (italic, bold) != style[:2]
        ):
            flush()
        if not chars:
            box = [x0, x1, char_top, char_bottom]
            style = (italic, bold, size)
        else:
            box = [
                min(box[0], x0),
                max(box[1], x1),
                min(box[2], char_top),
                max(box[3], char_bottom),
            ]
        chars.append(char)
    flush()
    textpage.close()
    return words


def _group_lines(words: list[_Word], page_index: int) -> list[_Line]:
    """Group words into visual lines by vertical overlap."""
    lines: list[list[_Word]] = []
    for word in sorted(words, key=lambda w: (w.top, w.x0)):
        height = max(word.bottom - word.top, 0.1)
        for line in reversed(lines[-3:]):
            top = statistics.median(w.top for w in line)
            bottom = statistics.median(w.bottom for w in line)
            overlap = min(bottom, word.bottom) - max(top, word.top)
            if overlap > 0.5 * min(height, bottom - top):
                line.append(word)
                break
        else:
            lines.append([word])
    for line in lines:
        line.sort(key=lambda w: w.x0)
    return [_line_from_words(page_index, line) for line in lines]


def _split_line(line: _Line, gutter_lo: float, gutter_hi: float) -> list[_Line]:
    """Split a line at a wide gap inside the gutter band of a two-column page."""
    for i in range(1, len(line.words)):
        prev, word = line.words[i - 1], line.words[i]
        gap = word.x0 - prev.x1
        if gap >= max(0.8 * prev.size, 6) and prev.x1 <= gutter_hi and word.x0 >= gutter_lo:
            return [
                _line_from_words(line.page, line.words[:i]),
                _line_from_words(line.page, line.words[i:]),
            ]
    return [line]


def _find_gutter(lines: list[_Line], width: float) -> tuple[float, float] | None:
    """Return the x-range of an empty vertical gutter near the page middle, if any."""
    if len(lines) < 10:
        return None
    step = 2.0
    bins = int(width / step) + 1
    coverage = [0] * bins
    for line in lines:
        for word in line.words:
            for b in range(int(word.x0 / step), min(bins, int(word.x1 / step) + 1)):
                coverage[b] += 1
    lo, hi = int(0.3 * bins), int(0.7 * bins)
    # Titles, author lists, and wide figures may cross the gutter on an otherwise
    # two-column page.
    allowed = max(2, len(lines) * 0.12)
    best: tuple[int, int] | None = None
    start = None
    for b in range(lo, hi + 1):
        empty = coverage[b] <= allowed
        if empty and start is None:
            start = b
        if (not empty or b == hi) and start is not None:
            end = b if empty else b - 1
            if best is None or end - start > best[1] - best[0]:
                best = (start, end)
            start = None
    if best is None or (best[1] - best[0] + 1) * step < 6:
        return None
    gutter_lo, gutter_hi = best[0] * step, (best[1] + 1) * step
    words = [w for line in lines for w in line.words]
    left = sum(1 for w in words if w.x1 <= gutter_lo)
    right = sum(1 for w in words if w.x0 >= gutter_hi)
    if left < 0.25 * len(words) or right < 0.25 * len(words):
        return None
    return gutter_lo, gutter_hi


def _strip_noise(line: _Line) -> None:
    """Drop stray OCR specks such as a lone dot at the start or end of a line."""
    words = line.words
    while len(words) > 1 and words[-1].text in NOISE_TOKENS:
        words.pop()
    while len(words) > 1 and words[0].text in NOISE_TOKENS - {"·"}:
        words.pop(0)
    line.words = [w for i, w in enumerate(words) if i == 0 or w.text != "·"]
    line.x0 = min(w.x0 for w in line.words)
    line.x1 = max(w.x1 for w in line.words)


def _drop_page_furniture(pages: list[_Page]) -> None:
    """Remove page numbers and running headers or footers."""

    def key(line: _Line) -> str:
        return re.sub(r"\d+", "#", line.text.lower()).strip()

    def in_margin(line: _Line, page: _Page) -> bool:
        return line.top < page.height * 0.1 or line.bottom > page.height * 0.9

    repeated = Counter(key(line) for page in pages for line in page.lines if in_margin(line, page))
    threshold = max(3, len(pages) // 2)
    for page in pages:
        ordered = sorted(page.lines, key=lambda line: line.top)
        edges = {id(line) for line in ordered[:1] + ordered[-1:]} if len(ordered) > 3 else set()
        kept = []
        for line in page.lines:
            at_edge = in_margin(line, page) or id(line) in edges
            if at_edge and len(line.text) <= 12 and PAGE_NUMBER_RE.match(line.text):
                continue
            if in_margin(line, page) and len(pages) >= 4 and repeated[key(line)] >= threshold:
                continue
            kept.append(line)
        page.lines = kept


class _Renderer:
    """Render pages once per scale and crop figures from the cached bitmaps."""

    def __init__(self, document):
        self.document = document
        self.cache: dict[tuple[int, float], Image.Image] = {}

    def page(self, index: int, scale: float) -> Image.Image:
        key = (index, scale)
        if key not in self.cache:
            if len(self.cache) > 4:
                self.cache.clear()
            bitmap = self.document[index].render(scale=scale, grayscale=False)
            self.cache[key] = bitmap.to_pil().convert("RGB")
        return self.cache[key]

    def crop(self, index: int, bbox: tuple[float, float, float, float]) -> Image.Image:
        image = self.page(index, FIGURE_SCALE)
        x0, top, x1, bottom = (value * FIGURE_SCALE for value in bbox)
        return image.crop(
            (
                max(0, int(x0)),
                max(0, int(top)),
                min(image.width, int(x1 + 1)),
                min(image.height, int(bottom + 1)),
            )
        )


def _is_grayscale(image: Image.Image) -> bool:
    small = image.resize((min(64, image.width), min(64, image.height)))
    pixels = small.convert("RGB").tobytes()
    return all(
        abs(pixels[i] - pixels[i + 1]) < 12 and abs(pixels[i + 1] - pixels[i + 2]) < 12
        for i in range(0, len(pixels), 3)
    )


def _encode_image(image: Image.Image) -> tuple[bytes, str]:
    if image.width > FIGURE_MAX_WIDTH:
        ratio = FIGURE_MAX_WIDTH / image.width
        image = image.resize((FIGURE_MAX_WIDTH, max(1, int(image.height * ratio))), Image.LANCZOS)
    rgb = image.convert("RGB")
    buf = BytesIO()
    # Scanned and line-art figures compress far better as grayscale PNG.
    if _is_grayscale(rgb):
        rgb.convert("L").save(buf, format="PNG", optimize=True)
        return buf.getvalue(), "png"
    rgb.save(buf, format="JPEG", quality=85)
    return buf.getvalue(), "jpg"


Box = tuple[float, float, float, float]


def _find_figures(
    image: Image.Image, width: float, height: float, lines: list[_Line]
) -> tuple[list[Box], list[Box]]:
    """Find inked regions not covered by text.

    Returns figure regions (drawings, charts, photos) and small dots, which are usually
    list bullets drawn as shapes instead of text.
    """
    image = image.convert("L")
    sx, sy = image.width / width, image.height / height
    draw = ImageDraw.Draw(image)
    # Mask words rather than whole lines: before column splitting a "line" can span
    # both columns and would hide bullets or figures in the gap.
    for word in (word for line in lines for word in line.words):
        pad = max(2.0, 0.25 * (word.bottom - word.top))
        draw.rectangle(
            (
                (word.x0 - pad) * sx,
                (word.top - pad) * sy,
                (word.x1 + pad) * sx,
                (word.bottom + pad) * sy,
            ),
            fill=255,
        )
    ink = image.point(lambda v: 255 if v < 160 else 0)
    cols, rows = max(1, int(width / DETECT_CELL)), max(1, int(height / DETECT_CELL))
    values = ink.resize((cols, rows), Image.BOX).tobytes()
    inked = {(i % cols, i // cols) for i, value in enumerate(values) if value > 6}

    seen: set[tuple[int, int]] = set()
    regions: list[Box] = []
    dots: list[Box] = []
    reach = 2  # bridge gaps of up to ~12pt between the strokes of one drawing
    for cell in inked:
        if cell in seen:
            continue
        stack, component = [cell], []
        seen.add(cell)
        while stack:
            cx, cy = stack.pop()
            component.append((cx, cy))
            for dx in range(-reach, reach + 1):
                for dy in range(-reach, reach + 1):
                    neighbor = (cx + dx, cy + dy)
                    if neighbor in inked and neighbor not in seen:
                        seen.add(neighbor)
                        stack.append(neighbor)
        xs = [c[0] for c in component]
        ys = [c[1] for c in component]
        x0, x1 = min(xs) * DETECT_CELL, (max(xs) + 1) * DETECT_CELL
        y0, y1 = min(ys) * DETECT_CELL, (max(ys) + 1) * DETECT_CELL
        fill = len(component) / ((max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1))
        if len(component) <= 8 and x1 - x0 <= 3 * DETECT_CELL:
            # Bullets of consecutive list items are close enough to join into one
            # component, so report each directly connected group separately.
            dots.extend(_small_groups(component))
            continue
        if x1 - x0 < 40 or y1 - y0 < 30 or len(component) < 20 or fill < 0.08:
            continue
        # Scanner borders and page frames enclose most of the page but contain little ink.
        if (x1 - x0) * (y1 - y0) > 0.4 * width * height and fill < 0.2:
            continue
        regions.append((float(x0), float(y0), float(x1), float(y1)))
    return regions, dots


def _small_groups(cells: list[tuple[int, int]]) -> list[Box]:
    remaining = set(cells)
    groups: list[Box] = []
    while remaining:
        stack = [remaining.pop()]
        group = []
        while stack:
            cx, cy = stack.pop()
            group.append((cx, cy))
            for neighbor in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    stack.append(neighbor)
        if len(group) <= 2:
            xs = [c[0] for c in group]
            ys = [c[1] for c in group]
            groups.append(
                (
                    float(min(xs) * DETECT_CELL),
                    float(min(ys) * DETECT_CELL),
                    float((max(xs) + 1) * DETECT_CELL),
                    float((max(ys) + 1) * DETECT_CELL),
                )
            )
    return groups


def _is_scanned(page, width: float, height: float) -> bool:
    """Whether the page is one large image, such as a scan with an OCR text layer."""
    for obj in page.get_objects(filter=(pdfium_c.FPDF_PAGEOBJ_IMAGE,), max_depth=2):
        left, bottom, right, top = obj.get_bounds()
        if (right - left) * (top - bottom) > 0.6 * width * height:
            return True
    return False


def _attach_bullets(lines: list[_Line], dots: list[Box]) -> None:
    """Turn bullet dots drawn beside the start of a line into a bullet word."""
    for x0, y0, x1, y1 in dots:
        middle = (y0 + y1) / 2
        for line in lines:
            em = line.size or 10.0
            if (
                line.top - 2 <= middle <= line.bottom + 2
                and 0 <= line.x0 - x1 + DETECT_CELL / 2 <= 2.5 * em
                and not STRONG_BULLET_RE.match(line.text)
            ):
                center = (x0 + x1) / 2
                bullet = _Word(
                    "•", center - 1.5, center + 1.5, line.top, line.bottom, em, False, False
                )
                line.words.insert(0, bullet)
                line.x0 = bullet.x0
                break


def _column_margins(lines: list[_Line]) -> tuple[float, float]:
    long_lines = [line for line in lines if len(line.text) > 25] or lines
    starts = Counter(round(line.x0 / 3) * 3 for line in long_lines)
    if not starts:
        return 0.0, 0.0
    left = starts.most_common(1)[0][0]
    left = min((line.x0 for line in long_lines if abs(line.x0 - left) <= 4), default=left)
    ends = sorted(line.x1 for line in long_lines)
    return left, ends[int(0.9 * (len(ends) - 1))]


def _is_dense(lines: list[_Line]) -> bool:
    return sum(1 for line in lines if line.figure is None and len(line.text) > 25) >= 8


def _assign_margins(lines: list[_Line], left: float, right: float) -> None:
    for line in lines:
        line.left, line.right = left, right


def _order_page(page: _Page, doc_margins: tuple[float, float] | None) -> list[_Line]:
    """Return lines in reading order with column margins attached."""
    gutter = _find_gutter([line for line in page.lines if line.figure is None], page.width)
    if gutter is None:
        _attach_bullets(page.lines, page.dots)
        lines = sorted(page.lines, key=lambda line: (line.top, line.x0))
        text_lines = [line for line in lines if line.figure is None]
        if _is_dense(text_lines) or doc_margins is None:
            left, right = _column_margins(text_lines) if text_lines else (0.0, page.width)
        else:
            # Title and other sparse pages have no reliable margins of their own.
            left, right = doc_margins
        _assign_margins(lines, left, right)
        return lines

    lo, hi = gutter
    split: list[_Line] = []
    for line in page.lines:
        split.extend(_split_line(line, lo, hi) if line.figure is None else [line])
    _attach_bullets([line for line in split if line.figure is None], page.dots)
    left_col = [line for line in split if line.x1 <= hi]
    right_col = [line for line in split if line.x0 >= lo and line.x1 > hi]
    full = [line for line in split if line.x0 < lo and line.x1 > hi]
    lmargins = _column_margins([ln for ln in left_col if ln.figure is None] or left_col)
    rmargins = _column_margins([ln for ln in right_col if ln.figure is None] or right_col)
    _assign_margins(left_col, *lmargins)
    _assign_margins(right_col, *rmargins)
    _assign_margins(full, lmargins[0], rmargins[1])

    # Full-width items (titles, wide figures) split the page into bands read column by column.
    ordered: list[_Line] = []
    band_top = -1.0
    for separator in [*sorted(full, key=lambda line: line.top), None]:
        band_bottom = separator.top if separator is not None else float("inf")
        for column in (left_col, right_col):
            ordered.extend(
                sorted(
                    (line for line in column if band_top <= line.top < band_bottom),
                    key=lambda line: (line.top, line.x0),
                )
            )
        if separator is not None:
            ordered.append(separator)
            band_top = separator.top
    return ordered


def _shared_centers(lines: list[_Line], em: float) -> set[int]:
    """Lines on sparse pages whose centers align with a differently sized line.

    Title pages are often scanned off-center, so margins alone cannot show centering.
    """
    text_lines = [line for line in lines if line.figure is None]
    if _is_dense(text_lines):
        return set()
    centered = set()
    for line in text_lines:
        for other in text_lines:
            if (
                other is not line
                and abs(line.center - other.center) < 0.5 * em
                and abs((line.x1 - line.x0) - (other.x1 - other.x0)) > 2 * em
            ):
                centered.add(id(line))
                break
    return centered


def _is_centered(line: _Line, em: float, shared: set[int] | None = None) -> bool:
    if line.figure is not None:
        return False
    if shared and id(line) in shared:
        return True
    width = line.right - line.left
    if width <= 0:
        return False
    left_gap, right_gap = line.x0 - line.left, line.right - line.x1
    if abs(line.center - (line.left + line.right) / 2) >= max(1.5 * em, 0.04 * width):
        return False
    if line.size >= 1.15 * em:
        # Display titles can fill most of the measure and still be centered.
        return min(left_gap, right_gap) > max(em, 0.02 * width)
    return line.x1 - line.x0 <= 0.85 * width and min(left_gap, right_gap) > 3 * em


def _all_bold(line: _Line) -> bool:
    return all(word.bold for word in line.words)


def _split_run_in_quotes(blocks: list[_Block], em: float) -> list[_Block]:
    """Separate a quotation that was read as the hanging indent of the line before it.

    Bibliography entries continue to the right margin; quotations are indented on both
    sides, so two or more continuation lines short of the margin mark a quotation.
    """
    result = []
    for block in blocks:
        rest = block.lines[1:]
        if (
            block.kind == "p"
            and block.cont_x0 is not None
            and block.cont_x0 - block.first_x0 > 1.2 * em
            and len(rest) >= 2
            and all(line.right - line.x1 > 0.8 * em for line in rest)
        ):
            block.lines = block.lines[:1]
            block.cont_x0 = None
            result.append(block)
            result.append(_Block("p", rest, first_x0=rest[0].x0 - rest[0].left, cont_x0=None))
            continue
        result.append(block)
    return result


def _build_blocks(lines: list[_Line], body_size: float, pitch: float) -> list[_Block]:
    """Group ordered lines into paragraphs, list items, quotes, and centered blocks."""
    em = body_size
    normal_gap = max(pitch - body_size, 0.5)
    tolerance = 0.8 * em
    blocks: list[_Block] = []
    prev: _Line | None = None
    current: _Block | None = None
    shared: set[int] = set()
    for page_index in dict.fromkeys(line.page for line in lines):
        shared |= _shared_centers([line for line in lines if line.page == page_index], em)

    def start(kind: str, line: _Line) -> _Block:
        block = _Block(kind=kind, lines=[line], first_x0=line.x0 - line.left)
        blocks.append(block)
        return block

    for line in lines:
        if line.figure is not None:
            current = start("figure", line)
            prev = line
            continue

        if (
            len(line.words) > 1
            and line.words[0].text in NOISE_TOKENS
            and line.x0 < line.left - 0.3 * em
        ):
            # A speck hanging in the margin is scanner noise, never a bullet.
            line.words = line.words[1:]
            line.x0 = min(w.x0 for w in line.words)
        offset = line.x0 - line.left
        broken = (
            prev is None
            or prev.figure is not None
            or prev.page != line.page
            or line.top < prev.top - 0.5 * em
            or abs(prev.left - line.left) > 2 * em
        )
        gap = 0.0 if broken else line.top - prev.bottom
        line_pitch = pitch if broken else line.top - prev.top
        large_gap = broken or gap > normal_gap + 0.45 * em or line_pitch > 1.6 * pitch
        centered = _is_centered(line, em, shared)
        is_bullet = bool(
            STRONG_BULLET_RE.match(line.text)
            or (WEAK_BULLET_RE.match(line.text) and (large_gap or offset > 0.5 * em))
        )
        size_jump = not broken and abs(line.size - prev.size) > 0.12 * body_size
        if not broken and _all_bold(prev) != _all_bold(line):
            # Run-in spacing is common under bold headings; the weight change is the break.
            size_jump = True
        kind = "center" if centered else ("li" if is_bullet else "p")

        if current is None or current.kind == "figure" or broken:
            # Cross-page and cross-column continuation is resolved after grouping.
            current = start(kind, line)
        elif current.kind == "center":
            # Subscripts and limits below a tall formula belong to the formula.
            math_tail = (
                len(line.text) <= 2
                and line.top - prev.bottom < 0.5 * em
                and min(ln.x0 for ln in current.lines) - em <= line.x0
                and line.x1 <= max(ln.x1 for ln in current.lines) + em
            )
            if math_tail or (centered and not large_gap and not size_jump):
                current.lines.append(line)
            else:
                current = start(kind, line)
        elif large_gap or is_bullet or centered or size_jump:
            current = start(kind, line)
        elif current.cont_x0 is None:
            if offset < current.first_x0 + tolerance:
                # Same indent, or a first-line indented paragraph returning to the margin.
                current.cont_x0 = offset
                current.lines.append(line)
            elif current.kind == "li" or line_pitch <= 1.08 * pitch:
                # Hanging indents: wrapped list items and bibliography entries.
                current.cont_x0 = offset
                current.lines.append(line)
            else:
                current = start("p", line)
        elif abs(offset - current.cont_x0) <= tolerance:
            current.lines.append(line)
        else:
            current = start(kind, line)
        prev = line

    blocks = _split_run_in_quotes(blocks, em)
    for block in blocks:
        if block.kind != "p" or block.first_x0 <= 1.2 * em:
            continue
        # A paragraph indented on every line (not just the first) is a quotation.
        cont = block.cont_x0 if block.cont_x0 is not None else block.first_x0
        right_gap = statistics.median(line.right - line.x1 for line in block.lines)
        if cont > 1.2 * em and (right_gap > 0.8 * em or len(block.lines) == 1):
            block.kind = "quote"
            line = block.lines[0]
            if len(block.lines) == 1 and abs((line.x0 - line.left) - (line.right - line.x1)) < em:
                # One indented line with equal space on both sides is centered, such as
                # a caption in a narrow column.
                block.kind = "center"
    return blocks


def _is_title_case(text: str) -> bool:
    words = re.findall(r"[A-Za-z][A-Za-z'’-]*", text)
    if not words or not words[0][0].isupper():
        return False
    significant = [w for w in words if len(w) > 3 and w.lower() not in MINOR_WORDS]
    if not significant:
        return True
    return sum(1 for w in significant if w[0].isupper()) >= 0.7 * len(significant)


def _classify_headings(blocks: list[_Block], body_size: float) -> None:
    def candidate(block: _Block) -> bool:
        if len(block.lines) > 3:
            return False
        # Large display type that happens to be indented is a title, not a quotation.
        return block.kind in ("p", "center") or (
            block.kind == "quote" and block.lines[0].size >= 1.15 * body_size
        )

    large_sizes = sorted(
        {
            round(block.lines[0].size * 2) / 2
            for block in blocks
            if candidate(block) and block.lines[0].size >= 1.15 * body_size
        },
        reverse=True,
    )
    for index, block in enumerate(blocks):
        if not candidate(block):
            continue
        text = block.text.strip()
        letters = [c for c in text if c.isalpha()]
        if not letters or len(text) > 140:
            continue
        words = text.split()
        size = round(block.lines[0].size * 2) / 2
        all_bold = all(w.bold for line in block.lines for w in line.words)
        numbered = NUMBERED_HEADING_RE.match(text)
        upper = sum(1 for c in letters if c.isupper()) / len(letters)
        ends_open = text[-1] not in TERMINAL_PUNCTUATION
        followed_by_text = index + 1 < len(blocks) and blocks[index + 1].kind in (
            "p",
            "li",
            "quote",
            "figure",
        )
        level = 0
        if size >= 1.15 * body_size and len(words) <= 20:
            level = min(large_sizes.index(size) + 1, 3)
        elif numbered and len(words) <= 14 and (ends_open or all_bold):
            rest = numbered.group("rest")
            if _is_title_case(rest) or rest.isupper():
                level = min(numbered.group("num").count(".") + 2, 4)
        elif upper > 0.9 and len(letters) >= 3 and len(words) <= 12 and block.kind == "p":
            level = 2
        elif all_bold and len(words) <= 14 and ends_open:
            level = 3
        elif (
            block.kind == "p"
            and len(block.lines) == 1
            and len(words) <= 6
            and ends_open
            and _is_title_case(text)
            and followed_by_text
        ):
            level = 3
        if level:
            block.kind = "heading"
            block.level = level


def _merge_blocks(blocks: list[_Block], body_size: float) -> list[_Block]:
    """Join multi-line headings and paragraphs that continue across page or column breaks."""
    merged: list[_Block] = []
    for block in blocks:
        prev = merged[-1] if merged else None
        if prev is None:
            merged.append(block)
            continue
        last, first = prev.lines[-1], block.lines[0]
        same_page = last.page == first.page and first.top > last.top
        if (
            prev.kind == block.kind == "heading"
            and prev.level == block.level
            and same_page
            and first.top - last.bottom < body_size
            and not NUMBERED_HEADING_RE.match(block.text)
        ):
            prev.lines.extend(block.lines)
            continue
        if block.kind == "p" and prev.kind in ("p", "li", "quote") and not same_page:
            em = max(first.size, 1.0)
            last_full = last.right - last.x1 < 2.5 * em
            continues = last_full or last.text[-1:] not in '.!?:"”)'
            expected = prev.cont_x0 if prev.cont_x0 is not None else prev.first_x0
            aligned = abs((first.x0 - first.left) - expected) <= 0.8 * em
            if continues and aligned and (last_full or not first.text[:1].isupper()):
                prev.lines.extend(block.lines)
                continue
        merged.append(block)
    return merged


def _hyphenated_words(pages: list[_Page]) -> set[str]:
    found = set()
    for page in pages:
        for line in page.lines:
            for word in line.words[:-1]:
                for match in re.finditer(r"[A-Za-z]+-[A-Za-z]+", word.text):
                    found.add(match.group(0).lower())
    return found


def _render_runs(
    lines: list[_Line],
    hyphenated: set[str],
    *,
    line_breaks: bool = False,
    allow_bold: bool = True,
) -> str:
    """Render words to HTML with italics and bold, repairing line-end hyphenation."""
    tokens: list[list] = []  # [text, italic, bold, separator before]
    for line_index, line in enumerate(lines):
        for word_index, word in enumerate(line.words):
            separator = " "
            if word_index == 0 and line_index > 0:
                prev_text = tokens[-1][0] if tokens else ""
                if line_breaks:
                    separator = "\n"
                elif prev_text.endswith(("-", SOFT_HYPHEN)) and word.text[:1].islower():
                    # pdfium cannot tell a wrapped word's hyphen from a compound's hyphen.
                    prev_text = prev_text.replace(SOFT_HYPHEN, "-")
                    tokens[-1][0] = prev_text
                    fragment = re.search(r"([A-Za-z]+)-$", prev_text)
                    tail = re.match(r"[A-Za-z]+", word.text)
                    # Keep the hyphen only for compounds this document hyphenates elsewhere.
                    if fragment and tail:
                        compound = f"{fragment.group(1)}-{tail.group(0)}".lower()
                        if compound not in hyphenated:
                            tokens[-1][0] = prev_text[:-1]
                    separator = ""
            elif word_index == 0:
                separator = ""
            tokens.append([word.text, word.italic, word.bold and allow_bold, separator])

    parts: list[str] = []
    italic_open = bold_open = False

    def close() -> None:
        nonlocal italic_open, bold_open
        if italic_open:
            parts.append("</em>")
            italic_open = False
        if bold_open:
            parts.append("</strong>")
            bold_open = False

    for text, italic, bold, separator in tokens:
        text = text.replace(SOFT_HYPHEN, "" if separator != "\n" else "-")
        if separator == "\n":
            close()
            parts.append("<br/>")
            separator = ""
        if (italic, bold) != (italic_open, bold_open):
            close()
            parts.append(separator)
            separator = ""
            if bold:
                parts.append("<strong>")
                bold_open = True
            if italic:
                parts.append("<em>")
                italic_open = True
        parts.append(separator + escape(text, quote=False))
    close()
    return "".join(parts)


def _looks_like_math(block: _Block) -> bool:
    if any(ch in MATH_CHARS for ch in block.text):
        return True
    return len(block.lines) > 1 and any(len(line.text.strip()) <= 2 for line in block.lines)


def _is_line_structured(block: _Block) -> bool:
    """Addresses and similar blocks whose short lines are breaks, not wrapping."""
    if len(block.lines) < 2:
        return False
    return all(line.right - line.x1 > 0.3 * (line.right - line.left) for line in block.lines)


def _pdf_title(metadata: dict, pages: list[_Page], url: str) -> str:
    meta_title = str(metadata.get("Title") or "").strip()
    meta_title = re.sub(r"^Microsoft (?:Word|PowerPoint) - ", "", meta_title)
    if meta_title and not re.search(r"\.(docx?|pdf|tex|dvi|pptx?)$|^untitled", meta_title, re.I):
        return meta_title

    for page in pages[:2]:
        candidates = sorted(
            (
                line
                for line in page.lines
                if line.figure is None and line.top < page.height * 0.6 and len(line.text) > 2
            ),
            key=lambda line: line.top,
        )
        if not candidates:
            continue
        largest = max(line.size for line in candidates)
        title_lines: list[_Line] = []
        for line in candidates:
            if abs(line.size - largest) < 0.3:
                if title_lines and line.top - title_lines[-1].bottom > 1.2 * largest:
                    break
                title_lines.append(line)
            elif title_lines:
                break
        title = re.sub(r"\s+[-–—]$", "", " ".join(line.text for line in title_lines)).strip()
        if 3 <= len(title) <= 200:
            return title

    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    name = re.sub(r"\.pdf$", "", name, flags=re.I).replace("_", " ").strip()
    return name or "Untitled PDF"


def _image_name(data: bytes, ext: str) -> str:
    return f"pdf-{hashlib.md5(data).hexdigest()}.{ext}"


def is_pdf(content: bytes, content_type: str = "") -> bool:
    """Return whether a downloaded response is a PDF document."""
    if content_type.split(";", 1)[0].strip().lower() in ("application/pdf", "application/x-pdf"):
        return True
    return b"%PDF-" in content[:1024]


def extract_pdf_article(data: bytes, url: str = "") -> Article:
    """Convert a PDF into a reflowable article with figures and a page-one cover."""
    try:
        document = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise PdfExtractionError(
            "The PDF could not be opened. It may be damaged or password protected."
        ) from exc
    try:
        return _extract(document, url)
    finally:
        document.close()


def _extract(document, url: str) -> Article:
    if len(document) > MAX_PDF_PAGES:
        raise PdfExtractionError(
            f"The PDF has {len(document)} pages; documents over {MAX_PDF_PAGES} pages "
            "are not converted."
        )
    renderer = _Renderer(document)
    images: dict[str, bytes] = {}
    pages: list[_Page] = []
    for index in range(len(document)):
        page = document[index]
        width, height = page.get_size()
        lines = _group_lines(_page_words(page), index)
        for line in lines:
            _strip_noise(line)
        pages.append(_Page(index, width, height, lines))

    _drop_page_furniture(pages)

    for page in pages:
        figures = []
        rendered = renderer.page(page.index, 1.0)
        regions, dots = _find_figures(rendered, page.width, page.height, page.lines)
        if not _is_scanned(document[page.index], page.width, page.height):
            # On scans, dust beside a line would look like a bullet.
            page.dots = dots
        for x0, top, x1, bottom in regions:
            # Text labels inside a figure belong to the image, not the prose.
            remaining = []
            for line in page.lines:
                words = [
                    w
                    for w in line.words
                    if not (
                        w.x0 >= x0 - 4
                        and w.x1 <= x1 + 4
                        and w.top >= top - 4
                        and w.bottom <= bottom + 4
                    )
                ]
                if len(words) == len(line.words):
                    remaining.append(line)
                elif words:
                    remaining.append(_line_from_words(line.page, words))
            page.lines = remaining
            encoded, ext = _encode_image(
                renderer.crop(page.index, (x0 - 4, top - 4, x1 + 4, bottom + 4))
            )
            name = _image_name(encoded, ext)
            images[name] = encoded
            figures.append(_Line(page.index, [], x0, x1, top, bottom, figure=name))
        page.lines.extend(figures)

    words = [w for page in pages for line in page.lines for w in line.words]
    if not words and not images:
        raise PdfExtractionError("No readable text or images were found in this PDF.")

    size_counts = Counter(round(w.size * 2) / 2 for w in words for _ in w.text)
    body_size = size_counts.most_common(1)[0][0] if size_counts else 12.0
    pitches = []
    for page in pages:
        ordered = sorted((ln for ln in page.lines if ln.figure is None), key=lambda ln: ln.top)
        for a, b in zip(ordered, ordered[1:], strict=False):
            if 0.8 * body_size < b.top - a.top < 2.5 * body_size:
                pitches.append(b.top - a.top)
    pitch = statistics.median(pitches) if pitches else 1.2 * body_size

    margins = [
        _column_margins([ln for ln in page.lines if ln.figure is None])
        for page in pages
        if _is_dense(page.lines) and _find_gutter(page.lines, page.width) is None
    ]
    doc_margins = (
        (statistics.median(m[0] for m in margins), statistics.median(m[1] for m in margins))
        if margins
        else None
    )

    ordered_lines = [line for page in pages for line in _order_page(page, doc_margins)]
    blocks = _build_blocks(ordered_lines, body_size, pitch)
    _classify_headings(blocks, body_size)
    blocks = _merge_blocks(blocks, body_size)

    dense_pages = {page.index for page in pages if _is_dense(page.lines)}
    hyphenated = _hyphenated_words(pages)
    html_parts: list[str] = []
    toc: list[tuple[int, str, str]] = []
    in_list = False
    for block in blocks:
        if block.kind != "li" and in_list:
            html_parts.append("</ul>")
            in_list = False
        if block.kind == "figure":
            name = block.lines[0].figure
            html_parts.append(f'<div class="figure"><img src="images/{name}" alt=""/></div>')
        elif block.kind == "heading":
            anchor = f"section-{len(toc) + 1}"
            toc.append((block.level, anchor, re.sub(r"\s+", " ", block.text).strip()))
            inner = _render_runs(block.lines, hyphenated, allow_bold=False)
            centered = all(_is_centered(line, body_size) for line in block.lines[:1])
            css = ' class="center"' if centered else ""
            html_parts.append(f'<h{block.level} id="{anchor}"{css}>{inner}</h{block.level}>')
        elif block.kind == "li":
            if not in_list:
                html_parts.append("<ul>")
                in_list = True
            first, *rest = block.lines
            if first.words and (
                STRONG_BULLET_RE.match(first.text) or WEAK_BULLET_RE.match(first.text)
            ):
                first = (
                    _line_from_words(first.page, first.words[1:]) if len(first.words) > 1 else None
                )
            lines = [first, *rest] if first is not None else rest
            html_parts.append(f"<li>{_render_runs(lines, hyphenated)}</li>")
        elif block.kind == "quote":
            inner = _render_runs(block.lines, hyphenated, line_breaks=_is_line_structured(block))
            html_parts.append(f"<blockquote><p>{inner}</p></blockquote>")
        elif (
            block.kind == "center"
            and block.lines[0].page in dense_pages
            and _looks_like_math(block)
        ):
            # Equations rarely survive text extraction intact, so show them as drawn.
            pad = 0.4 * body_size
            bbox = (
                min(line.x0 for line in block.lines) - 2 * pad,
                min(line.top for line in block.lines) - pad,
                max(line.x1 for line in block.lines) + 2 * pad,
                max(line.bottom for line in block.lines) + pad,
            )
            encoded, ext = _encode_image(renderer.crop(block.lines[0].page, bbox))
            name = _image_name(encoded, ext)
            images[name] = encoded
            column = block.lines[0].right - block.lines[0].left
            width = min(100, round(100 * (bbox[2] - bbox[0]) / max(column, 1.0)))
            html_parts.append(
                f'<div class="equation"><img src="images/{name}" alt="{escape(block.text)}" '
                f'style="width: {width}%"/></div>'
            )
        elif block.kind == "center":
            inner = _render_runs(block.lines, hyphenated, line_breaks=True)
            html_parts.append(f'<p class="center">{inner}</p>')
        elif _is_line_structured(block):
            html_parts.append(f"<p>{_render_runs(block.lines, hyphenated, line_breaks=True)}</p>")
        else:
            html_parts.append(f"<p>{_render_runs(block.lines, hyphenated)}</p>")
    if in_list:
        html_parts.append("</ul>")

    metadata = document.get_metadata_dict()
    cover = BytesIO()
    first_page = renderer.page(0, COVER_HEIGHT / pages[0].height)
    first_page.save(cover, format="JPEG", quality=85)

    return Article(
        title=_pdf_title(metadata, pages, url),
        author=str(metadata.get("Author") or "").strip() or "Unknown",
        published="",
        html_content="<div>" + "\n".join(html_parts) + "</div>",
        images=images,
        cover_image=cover.getvalue(),
        toc=[entry for entry in toc if entry[0] <= 3],
        show_header=False,
    )
