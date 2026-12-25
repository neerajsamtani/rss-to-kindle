"""Read an uploaded EPUB's text in reading order, or change its title."""

import posixpath
import zipfile
from dataclasses import dataclass
from io import BytesIO
from itertools import groupby
from urllib.parse import unquote

from lxml import etree

MAX_TEXT_BYTES = 50_000_000
MAX_UNPACKED_BYTES = 500_000_000
SECTION_CHARS = 20_000
BLOCKS = frozenset(
    "address article aside blockquote body dd div dl dt figcaption figure footer h1 h2 h3 h4 h5 h6 "
    "header hr li main nav ol p pre section table td th tr ul".split()
)
DC = "http://purl.org/dc/elements/1.1/"
XML = etree.XMLParser(resolve_entities=False, no_network=True)


class BookError(ValueError):
    """The file can't be read as an EPUB. The message is safe to show."""


@dataclass(frozen=True)
class Book:
    title: str
    language: str
    # Consecutive slices of the text, each short enough for one model call.
    sections: list[str]


UNREADABLE = (
    zipfile.BadZipFile,
    etree.XMLSyntaxError,
    KeyError,
    IndexError,
    RuntimeError,
    NotImplementedError,
)


def read_book(data: bytes) -> Book:
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            return _read(archive)
    except UNREADABLE as exc:
        raise BookError("This file is not a readable EPUB.") from exc


def retitle(data: bytes, title: str) -> bytes:
    """Return the EPUB with the title a Kindle shows replaced, and everything else as it was."""
    output = BytesIO()
    try:
        with zipfile.ZipFile(BytesIO(data)) as source, zipfile.ZipFile(output, "w") as target:
            if sum(item.file_size for item in source.infolist()) > MAX_UNPACKED_BYTES:
                raise BookError("This EPUB is too large.")
            opf = _package_path(source.read("META-INF/container.xml"))
            for item in source.infolist():
                content = source.read(item)
                if item.filename == opf:
                    content = _with_title(content, title)
                target.writestr(item, content)
    except UNREADABLE as exc:
        raise BookError("This file is not a readable EPUB.") from exc
    return output.getvalue()


def _package_path(container: bytes) -> str:
    root = etree.fromstring(container, XML)
    return root.xpath("//*[local-name()='rootfile']/@full-path")[0]


def _with_title(package: bytes, title: str) -> bytes:
    root = etree.fromstring(package, XML)
    metadata = root.xpath("//*[local-name()='metadata']")[0]
    found = metadata.xpath(".//*[local-name()='title']")
    element = found[0] if found else etree.SubElement(metadata, f"{{{DC}}}title")
    for child in list(element):
        element.remove(child)
    element.text = title
    return etree.tostring(root.getroottree(), encoding="utf-8", xml_declaration=True)


def _read(archive: zipfile.ZipFile) -> Book:
    if "META-INF/rights.xml" in archive.namelist():
        raise BookError("This EPUB is copy-protected.")
    budget = MAX_TEXT_BYTES

    def load(name: str) -> bytes:
        nonlocal budget
        # Read past the budget by one byte: the size in the zip directory can't be trusted.
        with archive.open(name) as file:
            content = file.read(budget + 1)
        budget -= len(content)
        if budget < 0:
            raise BookError("This EPUB is too large.")
        return content

    opf = _package_path(load("META-INF/container.xml"))
    package = etree.fromstring(load(opf), XML)

    def meta(name: str, default: str) -> str:
        values = package.xpath(f"//*[local-name()='metadata']//*[local-name()='{name}']/text()")
        return values[0].strip() if values else default

    manifest = {
        item.get("id"): posixpath.normpath(
            posixpath.join(posixpath.dirname(opf), unquote(item.get("href", "")))
        )
        for item in package.xpath("//*[local-name()='manifest']/*[local-name()='item']")
    }
    documents = [
        _paragraphs(load(manifest[ref.get("idref")]))
        for ref in package.xpath("//*[local-name()='spine']/*[local-name()='itemref']")
        if ref.get("linear") != "no"
    ]
    sections = _split(documents)
    if not sections:
        raise BookError("This EPUB has no readable text.")
    # Kindles match dictionaries on the base language, without a region.
    language = meta("language", "en").lower().replace("_", "-").split("-")[0]
    return Book(meta("title", "Untitled"), language, sections)


def _paragraphs(content: bytes) -> list[str]:
    root = etree.fromstring(content, etree.HTMLParser(encoding="utf-8", huge_tree=True))
    if root is None:
        return []

    def block(node):
        element = node.getparent()
        if node.is_tail:
            element = element.getparent()
        while element is not None and element.tag not in BLOCKS:
            element = element.getparent()
        return element

    nodes = root.xpath("//body//text()[not(ancestor::script or ancestor::style)]")
    texts = (
        " ".join("".join(map(_inline, group)).split()) for _, group in groupby(nodes, key=block)
    )
    return [text for text in texts if text]


def _inline(node) -> str:
    return f" {node}" if node.is_tail and node.getparent().tag == "br" else str(node)


def _split(documents: list[list[str]]) -> list[str]:
    sections: list[str] = []
    pending: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal size
        if pending:
            sections.append("\n\n".join(pending))
            pending.clear()
            size = 0

    for paragraphs in documents:
        # Prefer a chapter boundary once a section is reasonably full.
        if size > SECTION_CHARS / 2:
            flush()
        for paragraph in paragraphs:
            if size and size + len(paragraph) > SECTION_CHARS:
                flush()
            pending.append(paragraph)
            size += len(paragraph)
    flush()
    return sections
