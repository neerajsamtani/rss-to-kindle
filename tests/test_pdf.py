import ctypes
import unittest
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

import httpx
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from lxml import etree

from rss_to_kindle import extractor
from rss_to_kindle.fetcher import MAX_PDF_BYTES, FetchedPage
from rss_to_kindle.kindle import build_epub
from rss_to_kindle.pdf import extract_pdf_article, is_pdf
from rss_to_kindle.pipeline import ExtractionError, send_url_to_kindle

PDF_URL = "https://papers.example.edu/reports/queue-latency.pdf"
WIDTH, HEIGHT = 612, 792

# Lines of similar length so that the layout reads like justified body text.
BODY = [
    "Message queues sit at the center of most modern services and their",
    "behaviour determines how quickly a system recovers from an overload",
    "and how predictable its response times remain when demand changes.",
]


def make_pdf(pages: list[list[tuple]]) -> bytes:
    """Build a PDF from (x, top, text, font, size) text runs and ("rect", x, top, w, h)."""
    document = pdfium.PdfDocument.new()
    for items in pages:
        page = document.new_page(WIDTH, HEIGHT)
        for item in items:
            if item[0] == "rect":
                _, x, top, width, height = item
                obj = pdfium_c.FPDFPageObj_CreateNewRect(x, HEIGHT - top - height, width, height)
                pdfium_c.FPDFPageObj_SetFillColor(obj, 40, 80, 160, 255)
                pdfium_c.FPDFPath_SetDrawMode(obj, pdfium_c.FPDF_FILLMODE_ALTERNATE, 0)
            else:
                x, top, text, font, size = item
                obj = pdfium_c.FPDFPageObj_NewTextObj(document, font.encode(), size)
                encoded = (text + "\0").encode("utf-16-le")
                chars = (ctypes.c_ushort * (len(encoded) // 2)).from_buffer_copy(encoded)
                pdfium_c.FPDFText_SetText(obj, chars)
                pdfium_c.FPDFPageObj_Transform(obj, 1, 0, 0, 1, x, HEIGHT - top - size)
            pdfium_c.FPDFPage_InsertObject(page, obj)
        pdfium_c.FPDFPage_GenerateContent(page)
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def body_lines(top: float, lines: list[str], x: float = 72, size: float = 10) -> list[tuple]:
    return [(x, top + i * 12, text, "Times-Roman", size) for i, text in enumerate(lines)]


def paper_pdf() -> bytes:
    first = [
        (150, 72, "Measuring Latency in Queues", "Times-Bold", 20),
        (72, 120, "1. Introduction", "Times-Bold", 11),
        *body_lines(140, BODY),
        (
            72,
            176,
            "Batching amortizes the fixed cost of each round trip, and the concep-",
            "Times-Roman",
            10,
        ),
        (
            72,
            188,
            "tual trade-off is governed by the linger time of the producer client.",
            "Times-Roman",
            10,
        ),
        (72, 200, "Many operators call this a well-", "Times-Roman", 10),
        (72, 212, "known problem that", "Times-Roman", 10),
        (169, 212, "rarely", "Times-Italic", 10),
        (197, 212, "has a well-known answer.", "Times-Roman", 10),
        (
            84,
            236,
            "• Measure end-to-end latency for every message in the cluster.",
            "Times-Roman",
            10,
        ),
        (
            84,
            250,
            "• Characterize the tail behaviour of the queue under bursts of",
            "Times-Roman",
            10,
        ),
        (93, 262, "traffic from many producers.", "Times-Roman", 10),
        ("rect", 200, 300, 200, 120),
        (
            72,
            460,
            "The measurements below were collected over six months from four",
            "Times-Roman",
            10,
        ),
        (
            72,
            472,
            "production clusters that differ in hardware, replication, and the",
            "Times-Roman",
            10,
        ),
        (302, 740, "1", "Times-Roman", 10),
    ]
    second = [
        (
            72,
            72,
            "mix of workloads they serve, yet show the same latency distribution.",
            "Times-Roman",
            10,
        ),
        (72, 96, "2. Results", "Times-Bold", 11),
        *body_lines(116, BODY),
        (302, 740, "2", "Times-Roman", 10),
    ]
    return make_pdf([first, second])


class PdfReflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.article = extract_pdf_article(paper_pdf(), PDF_URL)
        cls.doc = etree.fromstring(cls.article.html_content)

    def text_of(self, xpath: str) -> list[str]:
        return [" ".join("".join(el.itertext()).split()) for el in self.doc.xpath(xpath)]

    def test_detects_pdf_by_content_type_or_signature(self) -> None:
        self.assertTrue(is_pdf(b"", "application/pdf; charset=binary"))
        self.assertTrue(is_pdf(b"\n%PDF-1.7\n...", "application/octet-stream"))
        self.assertFalse(is_pdf(b"<!doctype html><html></html>", "text/html"))

    def test_headings_become_sections_for_navigation(self) -> None:
        self.assertEqual(self.text_of("//h1"), ["Measuring Latency in Queues"])
        self.assertEqual(self.text_of("//h2"), ["1. Introduction", "2. Results"])
        self.assertEqual(
            [entry[2] for entry in self.article.toc],
            ["Measuring Latency in Queues", "1. Introduction", "2. Results"],
        )
        self.assertEqual(self.article.title, "Measuring Latency in Queues")

    def test_lines_reflow_into_paragraphs_with_hyphenation_repaired(self) -> None:
        paragraphs = self.text_of("//p")
        self.assertIn(" ".join(BODY), paragraphs)
        joined = " ".join(paragraphs)
        self.assertIn("the conceptual trade-off", joined)
        # A compound used elsewhere in the document keeps its hyphen across a line break.
        self.assertIn("call this a well-known problem", joined)
        self.assertEqual(self.doc.xpath("//em/text()"), ["rarely"])

    def test_paragraph_continues_across_page_break_without_page_numbers(self) -> None:
        paragraphs = self.text_of("//p")
        self.assertIn(
            "The measurements below were collected over six months from four production "
            "clusters that differ in hardware, replication, and the mix of workloads they "
            "serve, yet show the same latency distribution.",
            paragraphs,
        )
        self.assertNotIn("1", paragraphs)
        self.assertNotIn("2", paragraphs)

    def test_bullets_become_list_items_with_wrapped_text(self) -> None:
        self.assertEqual(
            self.text_of("//ul/li"),
            [
                "Measure end-to-end latency for every message in the cluster.",
                "Characterize the tail behaviour of the queue under bursts of traffic from "
                "many producers.",
            ],
        )

    def test_drawings_are_cropped_into_figures_in_reading_order(self) -> None:
        figures = self.doc.xpath("//div[@class='figure']/img/@src")
        self.assertEqual(len(figures), 1)
        name = figures[0].removeprefix("images/")
        self.assertIn(name, self.article.images)
        order = [el.tag for el in self.doc.iterchildren()]
        self.assertLess(order.index("ul"), order.index("div"))

    def test_two_columns_are_read_one_after_the_other(self) -> None:
        left = ["Left column text begins the article and", "continues down the first column."]
        right = ["Right column text follows only after the", "whole left column has been read."]
        lines = []
        for i in range(12):
            lines.append((72, 100 + i * 12, f"{left[i % 2]} {i}", "Times-Roman", 9))
            lines.append((320, 100 + i * 12, f"{right[i % 2]} {i}", "Times-Roman", 9))
        article = extract_pdf_article(make_pdf([lines]))
        text = " ".join(etree.fromstring(article.html_content).itertext())
        self.assertLess(text.index("first column. 11"), text.index("Right column text"))

    def test_epub_uses_first_page_as_cover_and_skips_generated_header(self) -> None:
        epub = ZipFile(BytesIO(build_epub(self.article)))
        names = set(epub.namelist())
        self.assertIn("EPUB/cover.jpg", names)
        chapter = epub.read("EPUB/article.xhtml").decode()
        self.assertNotIn("<em>By ", chapter)
        self.assertEqual(chapter.count("<h1"), 1)
        nav = epub.read("EPUB/nav.xhtml").decode()
        self.assertIn("article.xhtml#section-2", nav)
        for name in names:
            if name.endswith((".xhtml", ".opf", ".ncx")):
                etree.fromstring(epub.read(name))


class PdfPipelineTests(unittest.TestCase):
    def test_pdf_url_is_reflowed_instead_of_parsed_as_html(self) -> None:
        data = paper_pdf()
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            headers = httpx.Headers({"content-type": "application/pdf"})
            return FetchedPage(200, headers, data, url)

        stages: list[str] = []
        with patch.object(extractor, "safe_http_get", side_effect=fake_get):
            article = extractor.extract_url_article(PDF_URL, {}, on_stage=stages.append)

        self.assertEqual(stages, ["fetching", "extracting"])
        self.assertEqual(calls[0]["max_bytes"], MAX_PDF_BYTES)
        self.assertEqual(article.title, "Measuring Latency in Queues")
        self.assertIsNotNone(article.cover_image)

    def test_unreadable_pdf_is_a_safe_extraction_error(self) -> None:
        def fake_get(url, **kwargs):
            headers = httpx.Headers({"content-type": "application/pdf"})
            return FetchedPage(200, headers, b"%PDF-1.7 truncated", url)

        with (
            patch.object(extractor, "safe_http_get", side_effect=fake_get),
            self.assertRaises(ExtractionError) as raised,
        ):
            send_url_to_kindle(PDF_URL, {})
        self.assertIn("PDF could not be opened", raised.exception.user_message)


if __name__ == "__main__":
    unittest.main()
