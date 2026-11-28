"""Reflow PDF documents, including OCR'd scans, into Kindle-friendly article HTML.

Kindle shows emailed PDFs as fixed pages, which is hard to read for letter-sized papers on
a six-inch screen. This module rebuilds the reading order from the text layer: lines are
grouped into paragraphs, headings, list items, quotes, and centered blocks using their
geometry, while figures and centered equations are cropped from a page rendering so they
look exactly as they do in the PDF.
"""

import ctypes
import hashlib
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from html import escape, unescape
from io import BytesIO
from urllib.parse import unquote, urlsplit

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, ImageDraw

from .extractor import COVER_MAX_HEIGHT, UNKNOWN_AUTHOR, Article, EmptyArticleError

MAX_PDF_PAGES = 400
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
MATH_CHARS = set("=+×÷Σ∑∫√≤≥≠≈∞∂∏^∈∉⊂⊆∪∩∀∃→←↔⇒⇔∇∆αβγδεθλμπσφψω")
MATH_FONTS = (
    "math",
    "cmmi",
    "cmsy",
    "cmex",
    "msbm",
    "msam",
    "symbol",
    "txmi",
    "txsy",
    "txex",
    "mtmi",
    "mtsy",
    "rsfs",
    "eufm",
    "stix",
    "esint",
)
# Ordinary words of running prose, as opposed to numbers, symbols, or identifiers.
PROSE_WORD_RE = re.compile(r"^[(\[\"'“‘]?(?:[A-Za-z][a-z'’-]+|[A-Z][A-Z'’-]+)[.,;:!?)\]\"'”’]*$")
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
    math: bool = False
    script: str | None = None  # "sup" or "sub" for raised or lowered small text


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
    figure_width: int = 100  # displayed width as a percentage of the column

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words).replace(SOFT_HYPHEN, "-")

    @property
    def size(self) -> float:
        sizes = Counter(
            round(w.size * 2) / 2 for w in self.words if w.script is None for _ in w.text
        )
        return sizes.most_common(1)[0][0] if sizes else 0.0

    @property
    def center(self) -> float:
        return (self.x0 + self.x1) / 2


@dataclass
class _Block:
    kind: str  # p, heading, li, quote, center, figure, footnote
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
    words: list[_Word]
    lines: list[_Line] = field(default_factory=list)
    scanned: bool = False
    image_only: bool = False


@dataclass
class _Leaf:
    """A region of a page that reads as one column, with its x-extent."""

    lines: list[_Line]
    x_lo: float
    x_hi: float
    wide: bool  # spans the page's text width rather than one of several columns


def _line_from_words(page: int, words: list[_Word]) -> _Line:
    return _Line(
        page=page,
        words=words,
        x0=min(w.x0 for w in words),
        x1=max(w.x1 for w in words),
        top=min(w.top for w in words),
        bottom=max(w.bottom for w in words),
    )


def _font_info(textpage, index: int, buffer) -> tuple[bool, bool, bool]:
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
    math = any(token in name for token in MATH_FONTS)
    return italic, bold, math


def _xml_safe(text: str) -> str:
    return "".join(
        ch
        for ch in text
        if ch in "\t\n" or (ord(ch) >= 0x20 and not 0xD800 <= ord(ch) <= 0xDFFF and ch not in "￾￿")
    )


def _page_words(page) -> tuple[list[_Word], int]:
    """Read upright words in display coordinates with their font style.

    Returns the words and the number of characters that run sideways, such as margin
    stamps or the content of a page whose text is rotated.
    """
    textpage = page.get_textpage()
    width, height = page.get_size()
    rotation = math.radians(page.get_rotation())
    buffer = ctypes.create_string_buffer(256)
    matrix = pdfium_c.FS_MATRIX()
    device_x, device_y = ctypes.c_int(), ctypes.c_int()
    words: list[_Word] = []
    chars: list[str] = []
    box: list[float] = []
    style: tuple[bool, bool, bool, float] | None = None
    sideways = 0

    def to_display(x: float, y: float) -> tuple[float, float]:
        # Map PDF user space to top-left display space at 1/8 pt precision.
        pdfium_c.FPDF_PageToDevice(
            page,
            0,
            0,
            int(width * 8),
            int(height * 8),
            0,
            x,
            y,
            ctypes.byref(device_x),
            ctypes.byref(device_y),
        )
        return device_x.value / 8, device_y.value / 8

    def flush(soft_hyphen: bool = False) -> None:
        nonlocal chars, box, style
        text = _xml_safe("".join(chars).translate(LIGATURES)).strip()
        if text and style is not None:
            words.append(
                _Word(
                    text + (SOFT_HYPHEN if soft_hyphen else ""),
                    box[0],
                    box[1],
                    box[2],
                    box[3],
                    style[3],
                    style[0],
                    style[1],
                    style[2],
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
        angle = (pdfium_c.FPDFText_GetCharAngle(textpage, index) + rotation) % (2 * math.pi)
        if min(angle, 2 * math.pi - angle) > 0.05:
            sideways += 1
            flush()
            continue
        left, bottom, right, top = textpage.get_charbox(index, loose=True)
        xa, ya = to_display(left, top)
        xb, yb = to_display(right, bottom)
        x0, x1 = min(xa, xb), max(xa, xb)
        char_top, char_bottom = min(ya, yb), max(ya, yb)
        pdfium_c.FPDFText_GetMatrix(textpage, index, ctypes.byref(matrix))
        scale = (matrix.c**2 + matrix.d**2) ** 0.5 or 1.0
        size = pdfium_c.FPDFText_GetFontSize(textpage, index) * scale
        italic, bold, is_math = _font_info(textpage, index, buffer)
        if chars and (
            x0 - box[1] > 0.3 * size
            or x0 < box[0] - 0.5 * size
            or abs(char_top - box[2]) > 0.6 * size
            or (italic, bold) != style[:2]
            or abs(size - style[3]) > 0.15 * size
        ):
            flush()
        if not chars:
            box = [x0, x1, char_top, char_bottom]
            style = (italic, bold, is_math, size)
        else:
            box = [
                min(box[0], x0),
                max(box[1], x1),
                min(box[2], char_top),
                max(box[3], char_bottom),
            ]
            if is_math and not style[2]:
                style = (style[0], style[1], True, style[3])
        chars.append(char)
    flush()
    textpage.close()
    return words, sideways


def _group_lines(words: list[_Word], page_index: int) -> list[_Line]:
    """Group words into visual lines by vertical overlap, attaching sub- and superscripts."""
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

    # Small text just above or below a line and within its extent is a script of it
    # (exponents, indices, footnote markers) rather than a line of its own.
    merged: list[list[_Word]] = []
    for position, line in enumerate(lines):
        size = max(w.size for w in line)
        line_top = min(w.top for w in line)
        line_bottom = max(w.bottom for w in line)
        host = None
        best_distance = None
        for other in merged[-2:] + lines[position + 1 : position + 2]:
            other_size = statistics.median(w.size for w in other)
            top = min(w.top for w in other)
            bottom = max(w.bottom for w in other)
            gap = max(top - line_bottom, line_top - bottom)
            distance = abs((top + bottom) / 2 - (line_top + line_bottom) / 2)
            if (
                size < 0.85 * other_size
                and gap < 0.35 * other_size
                and min(w.x0 for w in line) >= min(w.x0 for w in other) - other_size
                and max(w.x1 for w in line) <= max(w.x1 for w in other) + other_size
                and len(line) <= 3
                and (best_distance is None or distance < best_distance)
            ):
                host, best_distance = other, distance
        if host is not None:
            host.extend(line)
        else:
            merged.append(line)

    # A wrap hyphen can only end a line, after a letter. Some PDFs put the marker after
    # nearly every word; where it shows up mid-line it means nothing anywhere nearby.
    for words_in_line in merged:
        words_in_line.sort(key=lambda w: w.x0)
    misplaced = sum(1 for line in merged for w in line[:-1] if w.text.endswith(SOFT_HYPHEN))
    for words_in_line in merged:
        for word in words_in_line:
            stem = word.text.removesuffix(SOFT_HYPHEN)
            if stem != word.text and (misplaced >= 3 or not stem[-1:].isalpha()):
                word.text = stem

    result = []
    for words_in_line in merged:
        if not words_in_line:
            continue
        words_in_line.sort(key=lambda w: w.x0)
        line = _line_from_words(page_index, words_in_line)
        _mark_scripts(line)
        result.append(line)
    return sorted(result, key=lambda line: (line.top, line.x0))


def _mark_scripts(line: _Line) -> None:
    sizes = [w.size for w in line.words]
    main = statistics.median(sizes)
    body = [w for w in line.words if w.size >= 0.9 * main] or line.words
    middle = statistics.median((w.top + w.bottom) / 2 for w in body)
    for word in line.words:
        if word.size >= 0.85 * main:
            continue
        center = (word.top + word.bottom) / 2
        if center < middle - 0.12 * main:
            word.script = "sup"
        elif center > middle + 0.12 * main:
            word.script = "sub"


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

    repeated = Counter(
        key(line)
        for page in pages
        for line in page.lines
        if line.figure is None and in_margin(line, page)
    )
    # Running heads often alternate between odd and even pages.
    threshold = max(3, len(pages) // 3)
    for page in pages:
        text_lines = sorted(
            (line for line in page.lines if line.figure is None), key=lambda line: line.top
        )
        edges = (
            {id(line) for line in text_lines[:1] + text_lines[-1:]}
            if len(text_lines) > 3
            else set()
        )
        kept = []
        for line in page.lines:
            if line.figure is None:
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
        left = min(max(0, int(x0)), image.width - 1)
        upper = min(max(0, int(top)), image.height - 1)
        right = max(left + 1, min(image.width, int(x1 + 1)))
        lower = max(upper + 1, min(image.height, int(bottom + 1)))
        return image.crop((left, upper, right, lower))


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
    image: Image.Image, width: float, height: float, words: list[_Word]
) -> tuple[list[Box], list[Box]]:
    """Find inked regions not covered by text.

    Returns figure regions (drawings, charts, photos) and small dots, which are usually
    list bullets drawn as shapes instead of text.
    """
    image = image.convert("L")
    sx, sy = image.width / width, image.height / height
    draw = ImageDraw.Draw(image)
    for word in words:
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


def _claim_figure_words(region: Box, words: list[_Word]) -> tuple[Box, list[_Word]]:
    """Take the labels that touch a drawing into it and pad it without reaching other text."""
    x0, top, x1, bottom = region
    inside: list[_Word] = []
    outside = list(words)
    changed = True
    while changed:
        changed = False
        remaining = []
        for w in outside:
            if w.x0 < x1 + 2 and w.x1 > x0 - 2 and w.top < bottom + 2 and w.bottom > top - 2:
                inside.append(w)
                x0, top = min(x0, w.x0), min(top, w.top)
                x1, bottom = max(x1, w.x1), max(bottom, w.bottom)
                changed = True
            else:
                remaining.append(w)
        outside = remaining
    pad_top = pad_bottom = pad_side = 4.0
    for w in outside:
        if w.x1 > x0 and w.x0 < x1:
            if w.bottom <= top:
                pad_top = min(pad_top, max(0.0, (top - w.bottom) / 2))
            elif w.top >= bottom:
                pad_bottom = min(pad_bottom, max(0.0, (w.top - bottom) / 2))
        elif w.top < bottom and w.bottom > top:
            pad_side = min(pad_side, max(0.0, min(abs(w.x0 - x1), abs(x0 - w.x1)) / 2))
    box = (x0 - pad_side, top - pad_top, x1 + pad_side, bottom + pad_bottom)
    return box, outside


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
    return sum(1 for line in lines if line.figure is None and len(line.text) > 25) >= 5


@dataclass
class _Item:
    """A word or figure box taking part in page segmentation."""

    x0: float
    x1: float
    top: float
    bottom: float
    word: _Word | None = None
    figure: _Line | None = None


def _prose_ratio(items: list[_Item]) -> float:
    words = [item.word for item in items if item.word is not None]
    if not words:
        return 1.0
    return sum(1 for w in words if PROSE_WORD_RE.match(w.text)) / len(words)


def _sides_are_columns(left: list[_Item], right: list[_Item], em: float) -> bool:
    """Both sides hold several lines of prose (or a figure), not table cells or labels."""
    for side in (left, right):
        if not side:
            return False
        extent = max(i.bottom for i in side) - min(i.top for i in side)
        if any(item.figure is not None for item in side) and extent > 2 * em:
            continue
        words = [item for item in side if item.word is not None]
        width = max(i.x1 for i in side) - min(i.x0 for i in side)
        if len(words) < 8 or extent < 2.5 * em or width < 6 * em or _prose_ratio(side) < 0.5:
            return False
    return True


def _find_gutter(items: list[_Item], em: float) -> tuple[float, float] | None:
    """Find a vertical gutter where text coverage drops far below the columns beside it.

    A few full-width lines (titles, footers, wide captions) may cross the gutter; the
    caller treats those as separators between multi-column sections.
    """
    x_min = int(min(item.x0 for item in items))
    x_max = int(max(item.x1 for item in items)) + 1
    if x_max - x_min < 12 * em:
        return None
    coverage = [0] * (x_max - x_min + 1)
    for item in items:
        for x in range(int(item.x0) - x_min, int(item.x1) - x_min + 1):
            coverage[x] += 1
    ordered = sorted(coverage)
    typical = ordered[int(0.6 * (len(ordered) - 1))]
    if typical < 3:
        return None
    limit = max(0.0, 0.3 * typical)
    best = None
    start = None
    for x, value in enumerate(coverage + [typical + 1]):
        if value <= limit and start is None:
            start = x
        elif value > limit and start is not None:
            lo, hi = start + x_min, x + x_min
            start = None
            # Ignore the page edges and gaps too narrow to separate columns.
            if hi - lo < max(0.8 * em, 6) or lo <= x_min + 2 * em or hi >= x_max - 2 * em:
                continue
            left = [item for item in items if item.x1 <= lo + 0.4 * (hi - lo)]
            right = [item for item in items if item.x0 >= hi - 0.4 * (hi - lo)]
            if not _sides_are_columns(left, right, em):
                continue
            if best is None or hi - lo > best[1] - best[0]:
                best = (lo, hi)
    return best


def _xy_cut(
    items: list[_Item], x_lo: float, x_hi: float, em: float, wide: bool, depth: int = 0
) -> list[tuple[list[_Item], float, float, bool]]:
    """Recursively segment a page into regions that each read as a single column."""
    if len(items) < 2 or depth > 8:
        return [(items, x_lo, x_hi, wide)]
    gutter = _find_gutter(items, em)
    if gutter is None:
        return [(items, x_lo, x_hi, wide)]
    lo, hi = gutter
    middle = (lo + hi) / 2
    # Words that only poke into the gutter (a long URL, say) still belong to a column.
    crossing = [item for item in items if min(item.x1, hi) - max(item.x0, lo) >= 0.4 * (hi - lo)]
    if not crossing:
        left = [item for item in items if (item.x0 + item.x1) / 2 < middle]
        right = [item for item in items if (item.x0 + item.x1) / 2 >= middle]
        return _xy_cut(left, x_lo, lo, em, False, depth + 1) + _xy_cut(
            right, hi, x_hi, em, False, depth + 1
        )

    # Full-width lines that cross the gutter split the region into sections, each of
    # which is read column by column.
    ranges: list[list[float]] = []
    for item in sorted(crossing, key=lambda item: item.top):
        if ranges and item.top <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], item.bottom)
        else:
            ranges.append([item.top, item.bottom])
    pieces: list[list[_Item]] = []
    keys: list[tuple[int, bool]] = []
    for item in sorted(items, key=lambda item: item.top):
        middle = (item.top + item.bottom) / 2
        position = 0
        separator = False
        for index, (top, bottom) in enumerate(ranges):
            if middle >= top - 0.5:
                position = index
                separator = middle <= bottom + 0.5
                if not separator:
                    position = index + 0.5
        key = (position, separator)
        if keys and keys[-1] == key:
            pieces[-1].append(item)
        elif key in keys:
            pieces[keys.index(key)].append(item)
        else:
            keys.append(key)
            pieces.append([item])
    if len(pieces) == 1:
        return [(items, x_lo, x_hi, wide)]
    result = []
    for piece in pieces:
        result.extend(_xy_cut(piece, x_lo, x_hi, em, wide, depth + 1))
    return result


def _wide_gaps(line: _Line, em: float) -> int:
    """Gaps wider than ordinary word spacing, as between table columns."""
    return sum(1 for a, b in zip(line.words, line.words[1:], strict=False) if b.x0 - a.x1 > 2 * em)


def _is_nonprose(line: _Line, em: float) -> bool:
    """Lines of equations, tables, or code, which read better as an image of the page."""
    if line.figure is not None or not line.words:
        return False
    text = line.text
    total = sum(len(w.text) for w in line.words)
    mathy = sum(len(w.text) for w in line.words if w.math) + sum(
        1 for ch in text if ch in MATH_CHARS
    )
    if total and mathy / total > 0.25:
        return True
    if _wide_gaps(line, em) >= 2:
        return True
    words = [w for w in line.words if w.script is None]
    # Numbers and citations are neutral in prose, but rows made mostly of them are data.
    lettered = [w for w in words if any(ch.isalpha() for ch in w.text)]
    numeric = [w for w in words if not any(ch.isalpha() for ch in w.text)]
    if len(numeric) >= 3 and len(numeric) > 2 * len(lettered):
        return True
    if len(lettered) >= 3:
        prose = sum(1 for w in lettered if PROSE_WORD_RE.match(w.text))
        return prose / len(lettered) < 0.34
    return False


def _is_display_math(line: _Line, lo: float, hi: float, em: float) -> bool:
    """A centered line with mathematical symbols between lines of text, such as a formula."""
    width = hi - lo
    if line.figure is not None or width < 15 * em:
        return False
    centered = (
        abs((line.x0 + line.x1) / 2 - (lo + hi) / 2) < 2 * em
        and line.x1 - line.x0 < 0.7 * width
        and line.x0 - lo > 2 * em
    )
    symbols = any(ch in MATH_CHARS for ch in line.text) or any(w.math for w in line.words)
    return centered and symbols


def _crop_nonprose(
    lines: list[_Line],
    em: float,
    page: _Page,
    renderer: "_Renderer",
    images: dict[str, bytes],
    bounds: tuple[float, float],
) -> list[_Line]:
    """Replace runs of equation, table, or code lines with an image of that region."""
    flags = [_is_nonprose(line, em) or _is_display_math(line, *bounds, em) for line in lines]

    # Header and footer rows of a table have column gaps but read like words.
    changed = True
    while changed:
        changed = False
        for i, line in enumerate(lines):
            if flags[i] or not _wide_gaps(line, em):
                continue
            for j in (i - 1, i + 1):
                if 0 <= j < len(lines) and flags[j]:
                    gap = max(lines[j].top - line.bottom, line.top - lines[j].bottom)
                    if gap < 1.2 * em:
                        flags[i] = changed = True
                        break
    result: list[_Line] = []
    index = 0
    while index < len(lines):
        if not flags[index]:
            result.append(lines[index])
            index += 1
            continue
        run = [lines[index]]
        index += 1
        # Column headings and labels just above a table or formula belong to it.
        while (
            result
            and result[-1].figure is None
            and run[0].top - result[-1].bottom < 1.2 * em
            and (
                (len(result[-1].words) <= 3 and len(result[-1].text) <= 12)
                or _wide_gaps(result[-1], em)
            )
        ):
            run.insert(0, result.pop())
        while index < len(lines):
            line = lines[index]
            close = line.top - run[-1].bottom < 1.2 * em
            # Equation numbers, limits, and short labels next to a formula join it.
            small = len(line.words) <= 3 and len(line.text) <= 12
            if close and (flags[index] or small):
                run.append(line)
                index += 1
            else:
                break
        strong = any(
            any(w.math for w in line.words) or any(ch in MATH_CHARS for ch in line.text)
            for line in run
        )
        if len(run) == 1 and not strong and _wide_gaps(run[0], em) < 2:
            result.extend(run)
            continue
        pad = 0.3 * em
        x0 = min(line.x0 for line in run) - pad
        x1 = max(line.x1 for line in run) + pad
        top = min(line.top for line in run) - pad
        bottom = max(line.bottom for line in run) + pad
        # Never bleed into the neighbouring lines of text.
        if result and result[-1].figure is None:
            top = max(top, result[-1].bottom + 0.5)
        if index < len(lines):
            bottom = min(bottom, lines[index].top - 0.5)
        encoded, ext = _encode_image(renderer.crop(page.index, (x0, top, x1, bottom)))
        name = _image_name(encoded, ext)
        images[name] = encoded
        figure = _Line(page.index, [], x0, x1, top, bottom, figure=name)
        result.append(figure)
    return result


def _attach_figure_widths(lines: list[_Line], x_lo: float, x_hi: float) -> None:
    width = max(x_hi - x_lo, 1.0)
    for line in lines:
        if line.figure is not None:
            line.figure_width = max(10, min(100, round(100 * (line.x1 - line.x0) / width)))


def _layout_page(
    page: _Page,
    em: float,
    renderer: "_Renderer",
    images: dict[str, bytes],
    figures: list[_Line],
    dots: list[Box],
) -> list[_Leaf]:
    """Segment a page into column regions and build each region's lines in reading order."""
    items = [_Item(w.x0, w.x1, w.top, w.bottom, word=w) for w in page.words]
    items += [_Item(f.x0, f.x1, f.top, f.bottom, figure=f) for f in figures]
    if not items:
        return []
    x_lo = min(item.x0 for item in items)
    x_hi = max(item.x1 for item in items)
    leaves = []
    for region, lo, hi, wide in _xy_cut(items, x_lo, x_hi, em, True):
        words = [item.word for item in region if item.word is not None]
        lines = _group_lines(words, page.index) if words else []
        for line in lines:
            _strip_noise(line)
        _attach_bullets(lines, dots)
        lines = _crop_nonprose(lines, em, page, renderer, images, (lo, hi))
        lines += [item.figure for item in region if item.figure is not None]
        lines.sort(key=lambda line: (line.top, line.x0))
        text_lines = [line for line in lines if line.figure is None]
        if sum(1 for line in text_lines if len(line.text) > 25) >= 4:
            left, right = _column_margins(text_lines)
        else:
            left, right = lo, hi
        for line in lines:
            line.left, line.right = left, right
        _attach_figure_widths(lines, left, right)
        leaves.append(_Leaf(lines, lo, hi, wide))
    return leaves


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


NUMBERED_ITEM_RE = re.compile(r"^(\d{1,2})[.)]\s+\S")


def _starts_numbered_item(lines: list[_Line], position: int, numbers: dict[int, int]) -> bool:
    """Whether a line starts an item of a numbered list (1., 2., 3. ...)."""
    line = lines[position]
    match = NUMBERED_ITEM_RE.match(line.text)
    if not match:
        return False
    value = int(match.group(1))
    column = round(line.left)
    if numbers.get(column) == value - 1:
        numbers[column] = value
        return True
    if value == 1:
        # Item 1 counts only if item 2 follows soon in the same column.
        for later in lines[position + 1 : position + 25]:
            if later.page != line.page:
                break
            if round(later.left) == column and later.text.startswith(("2.", "2)")):
                numbers[column] = 1
                return True
    return False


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

    numbers: dict[int, int] = {}  # column left margin -> last list item number
    for position, line in enumerate(lines):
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
        is_bullet = bool(
            STRONG_BULLET_RE.match(line.text)
            or (WEAK_BULLET_RE.match(line.text) and (large_gap or offset > 0.5 * em))
            or _starts_numbered_item(lines, position, numbers)
        )
        centered = not is_bullet and _is_centered(line, em, shared)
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
    # Consecutively numbered short items (1., 2., 3.) form a list, not a run of headings.
    numbered_list: set[int] = set()
    for index in range(len(blocks) - 1):
        a = NUMBERED_HEADING_RE.match(blocks[index].text)
        b = NUMBERED_HEADING_RE.match(blocks[index + 1].text)
        if a and b:
            num_a, num_b = a.group("num").split("."), b.group("num").split(".")
            if (
                len(num_a) == len(num_b)
                and num_a[:-1] == num_b[:-1]
                and int(num_b[-1]) == int(num_a[-1]) + 1
            ):
                numbered_list.update((index, index + 1))

    for index, block in enumerate(blocks):
        if not candidate(block) or index in numbered_list:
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


FOOTNOTE_START_RE = re.compile(r"^[\d*†‡§¶∗]+")


def _mark_footnotes(blocks: list[_Block], body_size: float, heights: dict[int, float]) -> None:
    """Mark small notes at the foot of a column, which interrupt the running text."""
    for index, block in enumerate(blocks):
        if block.kind not in ("p", "quote", "li"):
            continue
        first = block.lines[0]
        sizes = [line.size for line in block.lines]
        starts_with_marker = bool(first.words) and (
            first.words[0].script == "sup" or FOOTNOTE_START_RE.match(first.words[0].text)
        )
        if (
            max(sizes) > 0.9 * body_size
            or first.top < 0.55 * heights[first.page]
            or not starts_with_marker
        ):
            continue
        following = [
            other
            for other in blocks[index + 1 :]
            if other.lines[0].page == first.page and other.lines[0].left == first.left
        ]
        if all(max(line.size for line in other.lines) <= 0.9 * body_size for other in following):
            block.kind = "footnote"


def _merge_blocks(blocks: list[_Block], body_size: float) -> list[_Block]:
    """Join multi-line headings and paragraphs that continue across page or column breaks.

    Footnotes between the two halves of a paragraph are moved after it.
    """
    merged: list[_Block] = []
    pending: list[_Block] = []
    for block in blocks:
        if block.kind == "footnote":
            pending.append(block)
            continue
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
            lowercase = first.text[:1].islower()
            # A sentence left open and resumed in lowercase continues regardless of indent.
            if (continues and aligned and (last_full or lowercase)) or (
                last.text[-1:] not in '.!?:"”)' and lowercase
            ):
                prev.lines.extend(block.lines)
                continue
        merged.extend(pending)
        pending = []
        merged.append(block)
    merged.extend(pending)
    return merged


@dataclass
class _Vocabulary:
    """Words the document uses, to decide whether a line-end hyphen is part of a word."""

    hyphenated: set[str]
    words: set[str]

    def __contains__(self, compound: str) -> bool:
        if compound in self.hyphenated:
            return True
        head, _, tail = compound.partition("-")
        # Two words the document uses on their own, joined into a word it never uses,
        # are a compound such as "sequence-aligned" rather than a wrapped word.
        return (
            len(head) >= 3
            and len(tail) >= 3
            and head in self.words
            and tail in self.words
            and head + tail not in self.words
        )


def _hyphenated_words(pages: list[_Page]) -> _Vocabulary:
    hyphenated: set[str] = set()
    words: set[str] = set()
    for page in pages:
        for line in page.lines:
            for index, word in enumerate(line.words):
                text = word.text.lower()
                if index < len(line.words) - 1:
                    for match in re.finditer(r"[a-z]+-[a-z]+", text):
                        hyphenated.add(match.group(0))
                if not text.endswith(("-", SOFT_HYPHEN)):
                    words.update(re.findall(r"[a-z]+", text))
    return _Vocabulary(hyphenated, words)


def _render_runs(
    lines: list[_Line],
    hyphenated: "_Vocabulary | set[str]",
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
            if word.script is not None and separator == " ":
                separator = ""
            text = word.text
            if word.script is not None:
                text = f"\x00{word.script}\x00{text}"
            tokens.append([text, word.italic, word.bold and allow_bold, separator])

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

    for index, (text, italic, bold, separator) in enumerate(tokens):
        # A wrap hyphen that was not joined to a continuation (end of the block, or a kept
        # line break) is still visible on the page.
        visible = index == len(tokens) - 1 or tokens[index + 1][3] == "\n"
        text = text.replace(SOFT_HYPHEN, "-" if visible else "")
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
        if text.startswith("\x00"):
            _, script, body = text.split("\x00", 2)
            parts.append(f"{separator}<{script}>{escape(body, quote=False)}</{script}>")
        else:
            parts.append(separator + escape(text, quote=False))
    close()
    return "".join(parts)


def _is_line_structured(block: _Block) -> bool:
    """Addresses and similar blocks whose short lines are breaks, not wrapping."""
    if len(block.lines) < 2:
        return False
    return all(line.right - line.x1 > 0.3 * (line.right - line.left) for line in block.lines)


def _first_pages_words(pages: list[_Page]) -> set[str]:
    return {
        token
        for page in pages[:2]
        for line in page.lines
        for token in re.findall(r"[a-z0-9]+", line.text.lower())
    }


def _pdf_title(metadata: dict, pages: list[_Page], url: str) -> str:
    """Prefer the metadata title when the document's first pages actually show it."""
    meta_title = str(metadata.get("Title") or "").strip()
    meta_title = re.sub(r"^Microsoft (?:Word|PowerPoint) - ", "", meta_title)
    meta_words = re.findall(r"[a-z0-9]+", meta_title.lower())
    shown = _first_pages_words(pages)
    if meta_words and sum(1 for w in meta_words if w in shown) >= 0.6 * len(meta_words):
        return meta_title

    for page in pages[:2]:
        candidates = sorted(
            (
                line
                for line in page.lines
                if line.figure is None
                and line.top < page.height * 0.6
                and len(re.findall(r"[A-Za-z]{2,}", line.text)) >= 1
                and sum(c.isalpha() for c in line.text) >= 0.6 * len(line.text.replace(" ", ""))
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
        if 3 <= len(title) <= 200 and len(title.split()) >= 2:
            return title

    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    name = re.sub(r"\.pdf$", "", name, flags=re.I).replace("_", " ").strip()
    return name or "Untitled PDF"


def _pdf_author(metadata: dict, pages: list[_Page]) -> str:
    """Use the metadata author only when the first pages show that name."""
    author = str(metadata.get("Author") or "").strip()
    names = re.findall(r"[a-z]{2,}", author.lower())
    shown = _first_pages_words(pages)
    if names and any(name in shown for name in names):
        return author
    return UNKNOWN_AUTHOR


def _image_name(data: bytes, ext: str) -> str:
    return f"pdf-{hashlib.md5(data).hexdigest()}.{ext}"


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


def _page_image(page: _Page, renderer: "_Renderer", images: dict[str, bytes]) -> _Line:
    """Show a whole page (trimmed to its content) when it cannot be reflowed."""
    full = renderer.page(page.index, FIGURE_SCALE).convert("L")
    ink = full.point(lambda v: 255 if v < 200 else 0).getbbox()
    if ink is None:
        x0, top, x1, bottom = 0.0, 0.0, page.width, page.height
    else:
        pad = 6
        x0, top = ink[0] / FIGURE_SCALE - pad, ink[1] / FIGURE_SCALE - pad
        x1, bottom = ink[2] / FIGURE_SCALE + pad, ink[3] / FIGURE_SCALE + pad
    encoded, ext = _encode_image(renderer.crop(page.index, (x0, top, x1, bottom)))
    name = _image_name(encoded, ext)
    images[name] = encoded
    line = _Line(page.index, [], x0, x1, top, bottom, 0.0, page.width, figure=name)
    return line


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
        pdf_page = document[index]
        width, height = pdf_page.get_size()
        words, sideways = _page_words(pdf_page)
        page = _Page(index, width, height, words)
        page.scanned = _is_scanned(pdf_page, width, height)
        # Pages whose text mostly runs sideways (rotated tables) cannot be reflowed;
        # a few sideways characters are margin stamps and are simply dropped.
        page.image_only = sideways > max(20, len("".join(w.text for w in words)))
        pages.append(page)

    words = [w for page in pages for w in page.words]
    size_counts = Counter(round(w.size * 2) / 2 for w in words for _ in w.text)
    body_size = size_counts.most_common(1)[0][0] if size_counts else 12.0

    leaves: list[_Leaf] = []
    for page in pages:
        rendered = renderer.page(page.index, 1.0)
        regions, dots = (
            ([], [])
            if page.image_only
            else _find_figures(rendered, page.width, page.height, page.words)
        )
        if page.scanned:
            # On scans, dust beside a line would look like a bullet.
            dots = []
        covered = sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in regions)
        if not page.image_only and page.scanned and covered > 0.25 * page.width * page.height:
            # A scan whose ink is mostly outside the text layer has no usable OCR.
            page.image_only = True
        if page.image_only or (not page.words and regions):
            page.lines = [_page_image(page, renderer, images)]
            _attach_figure_widths(page.lines, 0.0, page.width)
            leaves.append(_Leaf(page.lines, 0.0, page.width, True))
            continue

        figures = []
        for region in regions:
            box, page.words = _claim_figure_words(region, page.words)
            encoded, ext = _encode_image(renderer.crop(page.index, box))
            name = _image_name(encoded, ext)
            images[name] = encoded
            figures.append(_Line(page.index, [], box[0], box[2], box[1], box[3], figure=name))

        page_leaves = _layout_page(page, body_size, renderer, images, figures, dots)
        leaves.extend(page_leaves)
        page.lines = [line for leaf in page_leaves for line in leaf.lines]

    if not any(page.lines for page in pages):
        raise PdfExtractionError("No readable text or images were found in this PDF.")

    # Title and other sparse pages have no reliable margins of their own, so they use the
    # typical margins of the document's full-width text.
    wide_margins = [
        (leaf.lines[0].left, leaf.lines[0].right)
        for leaf in leaves
        if leaf.wide and _is_dense(leaf.lines)
    ]
    if wide_margins:
        doc_left = statistics.median(m[0] for m in wide_margins)
        doc_right = statistics.median(m[1] for m in wide_margins)
        for leaf in leaves:
            if leaf.wide and leaf.lines and not _is_dense(leaf.lines):
                for line in leaf.lines:
                    line.left, line.right = doc_left, doc_right
                _attach_figure_widths(leaf.lines, doc_left, doc_right)

    _drop_page_furniture(pages)
    kept = {id(line) for page in pages for line in page.lines}
    ordered_lines = [line for leaf in leaves for line in leaf.lines if id(line) in kept]

    pitches = []
    for a, b in zip(ordered_lines, ordered_lines[1:], strict=False):
        if a.figure is None and b.figure is None and a.page == b.page and a.left == b.left:
            if 0.8 * body_size < b.top - a.top < 2.5 * body_size:
                pitches.append(b.top - a.top)
    pitch = statistics.median(pitches) if pitches else 1.2 * body_size

    blocks = _build_blocks(ordered_lines, body_size, pitch)
    _classify_headings(blocks, body_size)
    _mark_footnotes(blocks, body_size, {page.index: page.height for page in pages})
    blocks = _merge_blocks(blocks, body_size)

    hyphenated = _hyphenated_words(pages)
    html_parts: list[str] = []
    toc: list[tuple[int, str, str]] = []
    in_list: str | None = None
    for block in blocks:
        list_kind = None
        if block.kind == "li":
            list_kind = "numbered" if NUMBERED_ITEM_RE.match(block.lines[0].text) else "bullets"
        if in_list and list_kind != in_list:
            html_parts.append("</ul>")
            in_list = None
        if block.kind == "figure":
            line = block.lines[0]
            html_parts.append(
                f'<div class="figure"><img src="images/{line.figure}" alt="" '
                f'style="width: {line.figure_width}%"/></div>'
            )
        elif block.kind == "heading":
            anchor = f"section-{len(toc) + 1}"
            inner = _render_runs(block.lines, hyphenated, allow_bold=False)
            # Use the rendered text so the menu shows repaired hyphenation, like the heading.
            title = unescape(re.sub(r"<[^>]+>", "", re.sub(r"</?su[bp]>", " ", inner)))
            toc.append((block.level, anchor, re.sub(r"\s+", " ", title).strip()))
            centered = _is_centered(block.lines[0], body_size)
            css = ' class="center"' if centered else ""
            html_parts.append(f'<h{block.level} id="{anchor}"{css}>{inner}</h{block.level}>')
        elif block.kind == "li":
            if not in_list:
                # Numbered items keep their own numbers, so that list shows no bullets.
                css = ' class="numbered"' if list_kind == "numbered" else ""
                html_parts.append(f"<ul{css}>")
                in_list = list_kind
            first, *rest = block.lines
            if (
                first.words
                and not NUMBERED_ITEM_RE.match(first.text)
                and (STRONG_BULLET_RE.match(first.text) or WEAK_BULLET_RE.match(first.text))
            ):
                first = (
                    _line_from_words(first.page, first.words[1:]) if len(first.words) > 1 else None
                )
            lines = [first, *rest] if first is not None else rest
            html_parts.append(f"<li>{_render_runs(lines, hyphenated)}</li>")
        elif block.kind == "quote":
            inner = _render_runs(block.lines, hyphenated, line_breaks=_is_line_structured(block))
            html_parts.append(f"<blockquote><p>{inner}</p></blockquote>")
        elif block.kind == "footnote":
            html_parts.append(f'<p class="footnote">{_render_runs(block.lines, hyphenated)}</p>')
        elif block.kind == "center":
            inner = _render_runs(block.lines, hyphenated, line_breaks=True)
            html_parts.append(f'<p class="center">{inner}</p>')
        elif _is_line_structured(block):
            html_parts.append(f"<p>{_render_runs(block.lines, hyphenated, line_breaks=True)}</p>")
        else:
            html_parts.append(f"<p>{_render_runs(block.lines, hyphenated)}</p>")
    if in_list:
        html_parts.append("</ul>")

    metadata = {key: _xml_safe(str(value)) for key, value in document.get_metadata_dict().items()}
    cover = BytesIO()
    first_page = renderer.page(0, COVER_MAX_HEIGHT / pages[0].height)
    first_page.save(cover, format="JPEG", quality=85)

    return Article(
        title=_pdf_title(metadata, pages, url),
        author=_pdf_author(metadata, pages),
        published="",
        html_content="<div>" + "\n".join(html_parts) + "</div>",
        images=images,
        cover_image=cover.getvalue(),
        toc=[entry for entry in toc if entry[0] <= 3],
        show_header=False,
    )
