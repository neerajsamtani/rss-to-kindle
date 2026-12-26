"""Turn SVG drawings into PNGs, because Kindle cannot reflow a book containing SVG."""

import re
from io import BytesIO
from pathlib import Path

import lxml.etree
import lxml.html
import resvg_py
from PIL import Image

SVG_NS = "http://www.w3.org/2000/svg"
# Bundled because Lambda and slim Docker images have no fonts, which would erase every label.
# Its letters are as wide as Arial's, so labels fit where most diagrams place them.
FONT = str(Path(__file__).parent / "fonts" / "LiberationSans-Regular.ttf")
FONT_FAMILY = "Liberation Sans"
MAX_SVG_BYTES = 5 * 1024 * 1024
MAX_WIDTH, MAX_HEIGHT = 1200, 1600
MAX_ICON_SIZE = 48
DEFAULT_SIZE = (300.0, 150.0)

# HTML parsing lowercases names, but SVG is case-sensitive.
_CAMEL_CASE = {
    name.lower(): name
    for name in (
        "clipPath feBlend feColorMatrix feComponentTransfer feComposite feConvolveMatrix "
        "feDiffuseLighting feDisplacementMap feDistantLight feDropShadow feFlood feFuncA feFuncB "
        "feFuncG feFuncR feGaussianBlur feImage feMerge feMergeNode feMorphology feOffset "
        "fePointLight feSpecularLighting feSpotLight feTile feTurbulence foreignObject "
        "linearGradient radialGradient textPath baseFrequency clipPathUnits diffuseConstant "
        "edgeMode filterUnits gradientTransform gradientUnits kernelMatrix kernelUnitLength "
        "lengthAdjust limitingConeAngle markerHeight markerUnits markerWidth maskContentUnits "
        "maskUnits numOctaves pathLength patternContentUnits patternTransform patternUnits "
        "pointsAtX pointsAtY pointsAtZ preserveAlpha preserveAspectRatio primitiveUnits refX refY "
        "requiredExtensions requiredFeatures specularConstant specularExponent spreadMethod "
        "startOffset stdDeviation surfaceScale systemLanguage tableValues targetX targetY "
        "textLength viewBox xChannelSelector yChannelSelector"
    ).split()
}
# Pixels per CSS unit; an ex is about half an em.
_UNITS = {
    "": 1,
    "px": 1,
    "em": 16,
    "rem": 16,
    "ex": 8,
    "pt": 4 / 3,
    "in": 96,
    "cm": 37.8,
    "mm": 3.78,
}


def is_svg(data: bytes) -> bool:
    return b"<svg" in data[:2048].lower()


def _length(value: str | None) -> float | None:
    match = re.fullmatch(r"\s*([\d.]+)\s*([a-z]*)\s*", (value or "").lower())
    if not match or match[2] not in _UNITS:
        return None
    try:
        return float(match[1]) * _UNITS[match[2]]
    except ValueError:
        return None


def _size(svg: lxml.etree._Element) -> tuple[float, float] | None:
    """Return the CSS pixel size, or None when the drawing declares no usable one."""
    style = dict(re.findall(r"(?:^|;)\s*(width|height)\s*:\s*([^;]+)", svg.get("style") or ""))
    width = _length(style.get("width") or svg.get("width"))
    height = _length(style.get("height") or svg.get("height"))
    try:
        box = re.split(r"[\s,]+", (svg.get("viewBox") or svg.get("viewbox") or "").strip())
        box_width, box_height = float(box[2]), float(box[3])
        ratio = box_width / box_height
    except (IndexError, ValueError, ZeroDivisionError):
        return (width, height) if width is not None and height is not None else None
    if width is None and height is None:
        return box_width, box_height
    if width is None:
        return height * ratio, height
    return width, height if height is not None else width / ratio


def has_text(svg: lxml.etree._Element) -> bool:
    return bool(
        svg.xpath(
            './/text()[normalize-space()][not(ancestor::*[local-name()="title" or '
            'local-name()="desc" or local-name()="style" or local-name()="script"])]'
        )
    )


def is_decorative(svg: lxml.html.HtmlElement) -> bool:
    """Recognize icons and hidden symbol sheets, as opposed to drawings worth keeping."""
    size = _size(svg)
    if (size and not min(size)) or re.search(r"display\s*:\s*none", svg.get("style") or ""):
        return True
    if has_text(svg) or svg.xpath("ancestor::mjx-container"):
        return False
    return bool(
        svg.get("aria-hidden") == "true"
        or "icon" in (svg.get("class") or "").lower()
        or svg.xpath("ancestor::a | ancestor::button")
        or (size and max(size) <= MAX_ICON_SIZE)
    )


def _to_xml(element: lxml.etree._Element) -> lxml.etree._Element:
    """Rebuild HTML-parsed SVG as real SVG: namespaced, with its original name casing."""
    result = lxml.etree.Element(
        f"{{{SVG_NS}}}{_CAMEL_CASE.get(element.tag, element.tag)}", nsmap={None: SVG_NS}
    )
    for name, value in element.attrib.items():
        name = "href" if name == "xlink:href" else name
        if ":" not in name and name != "xmlns" and not name.startswith("on"):
            try:
                result.set(_CAMEL_CASE.get(name, name), value)
            except ValueError:
                continue
    result.text = element.text
    for child in element:
        if isinstance(child.tag, str) and re.fullmatch(r"[A-Za-z][\w.-]*", child.tag):
            result.append(_to_xml(child))
            result[-1].tail = child.tail
    return result


def prepare_inline_svg(svg: lxml.html.HtmlElement) -> bytes:
    """Make an inline drawing self-contained, with the page styles and symbols it relies on."""
    page = svg.getroottree()
    drawing = _to_xml(svg)
    drawing.tail = None
    defs = lxml.etree.SubElement(drawing, f"{{{SVG_NS}}}defs")
    present = {element.get("id") for element in drawing.iter()}
    pending = [drawing]
    while pending:
        references = set(
            re.findall(
                r'(?:href="|url\([\'"]?)#([^"\')]+)',
                lxml.etree.tostring(pending.pop(), encoding="unicode"),
            )
        )
        for name in sorted(references - present):
            present.add(name)
            for target in page.xpath("//*[@id=$name]", name=name)[:1]:
                symbol = _to_xml(target)
                symbol.tail = None
                defs.append(symbol)
                present.update(element.get("id") for element in symbol.iter())
                pending.append(symbol)

    css = "\n".join(page.xpath("//style[not(ancestor::svg)]/text()"))
    if css:
        style = lxml.etree.Element(f"{{{SVG_NS}}}style")
        style.text = css
        drawing.insert(0, style)
    return lxml.etree.tostring(drawing)


def _resolve_variables(markup: str) -> str:
    """Substitute CSS variables, which the renderer would otherwise paint solid black."""
    variables: dict[str, str] = {}
    for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;}\"<]+)", markup):
        # The first definition is normally the light theme; later ones override it for dark mode.
        variables.setdefault(name, value.strip())
    for _ in range(5):
        markup, count = re.subn(
            r"var\(\s*(--[\w-]+)\s*(?:,\s*([^()]*(?:\([^()]*\))?[^()]*))?\)",
            lambda match: variables.get(match[1]) or (match[2] or "currentColor").strip(),
            markup,
        )
        if not count:
            break
    return markup


def render_svg(data: bytes) -> tuple[bytes, int] | None:
    """Return a PNG and its display width in CSS pixels, or None if nothing can be drawn."""
    if len(data) > MAX_SVG_BYTES:
        return None
    try:
        parser = lxml.etree.XMLParser(resolve_entities=False, no_network=True)
        svg = lxml.etree.fromstring(data, parser)
        # HTML labels are not SVG. Drawings that offer a plain alternative still work.
        for label in svg.xpath('//*[local-name()="foreignObject"]'):
            alternative = label.xpath(
                'parent::*[local-name()="switch"]/*[local-name()!="foreignObject"]'
            )
            if has_text(label) and not alternative:
                return None
            label.getparent().remove(label)
        for element in svg.iter():
            for name, value in list(element.attrib.items()):
                # The renderer would open other references as local files.
                if lxml.etree.QName(name).localname == "href" and not value.startswith(
                    ("#", "data:")
                ):
                    del element.attrib[name]

        size = _size(svg)
        if size and not min(size):
            return None
        for name in ("width", "height"):
            svg.attrib.pop(name, None)
            if size:
                svg.set(name, str(size[name == "height"]))
        zoom = (
            min(
                2.0,
                *(limit / side for limit, side in zip((MAX_WIDTH, MAX_HEIGHT), size, strict=True)),
            )
            if size
            else 1.0
        )
        png = resvg_py.svg_to_bytes(
            svg_string=_resolve_variables(lxml.etree.tostring(svg, encoding="unicode")),
            zoom=zoom,
            background="white",
            skip_system_fonts=True,
            font_files=[FONT],
            font_family=FONT_FAMILY,
            serif_family=FONT_FAMILY,
            sans_serif_family=FONT_FAMILY,
            monospace_family=FONT_FAMILY,
        )
        with Image.open(BytesIO(png)) as image:
            if all(low == high for low, high in image.convert("RGB").getextrema()):
                return None
            return png, round(image.width / zoom)
    except (ValueError, lxml.etree.LxmlError, OSError):
        return None
    except BaseException as exc:
        # A Rust panic is not an Exception, and would otherwise end the worker over one drawing.
        if type(exc).__name__ != "PanicException":
            raise
        return None
