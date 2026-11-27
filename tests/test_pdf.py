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
from rss_to_kindle.pdf import _Line, _Page, _pdf_title, _Word, extract_pdf_article, is_pdf
from rss_to_kindle.pipeline import ExtractionError, send_url_to_kindle

PDF_URL = "https://papers.example.edu/reports/queue-latency.pdf"
WIDTH, HEIGHT = 612, 792

# Lines of similar length so that the layout reads like justified body text.
BODY = [
    "Message queues sit at the center of most modern services and their",
    "behaviour determines how quickly a system recovers from an overload",
    "and how predictable its response times remain when demand changes.",
]


def make_pdf(pages: list[list[tuple]], rotations: dict[int, int] | None = None) -> bytes:
    """Build a PDF from drawing instructions.

    Items are (x, top, text, font, size) text runs, ("rect", x, top, w, h) filled
    rectangles, and ("turned", x, top, text, font, size, matrix) text with a rotation
    matrix (a, b, c, d). ``rotations`` maps page index to quarter turns of /Rotate.
    """
    document = pdfium.PdfDocument.new()
    for index, items in enumerate(pages):
        page = document.new_page(WIDTH, HEIGHT)
        for item in items:
            if item[0] == "rect":
                _, x, top, width, height = item
                obj = pdfium_c.FPDFPageObj_CreateNewRect(x, HEIGHT - top - height, width, height)
                pdfium_c.FPDFPageObj_SetFillColor(obj, 40, 80, 160, 255)
                pdfium_c.FPDFPath_SetDrawMode(obj, pdfium_c.FPDF_FILLMODE_ALTERNATE, 0)
            else:
                matrix = (1, 0, 0, 1)
                if item[0] == "turned":
                    _, x, top, text, font, size, matrix = item
                else:
                    x, top, text, font, size = item
                obj = pdfium_c.FPDFPageObj_NewTextObj(document, font.encode(), size)
                encoded = (text + "\0").encode("utf-16-le")
                chars = (ctypes.c_ushort * (len(encoded) // 2)).from_buffer_copy(encoded)
                pdfium_c.FPDFText_SetText(obj, chars)
                pdfium_c.FPDFPageObj_Transform(obj, *matrix, x, HEIGHT - top - size)
            pdfium_c.FPDFPage_InsertObject(page, obj)
        pdfium_c.FPDFPage_GenerateContent(page)
        if rotations and index in rotations:
            pdfium_c.FPDFPage_SetRotation(page, rotations[index])
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def column(x: float, top: float, label: str, count: int, size: float = 9) -> list[tuple]:
    """A column of prose lines numbered so their reading order can be checked."""
    words = "the system keeps every reader informed about its progress and its state"
    return [
        (x, top + i * 11, f"{label}{i} {words}"[: 34 if size == 9 else 70], "Times-Roman", size)
        for i in range(count)
    ]


def html_of(data: bytes) -> etree._Element:
    return etree.fromstring(extract_pdf_article(data).html_content)


def text_of(doc: etree._Element) -> str:
    return " ".join(" ".join(doc.itertext()).split())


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


class PdfLayoutTests(unittest.TestCase):
    def test_three_columns_under_a_full_width_title_read_column_by_column(self) -> None:
        items = [(150, 60, "A Newsletter With Three Columns", "Times-Bold", 18)]
        items += column(50, 110, "alpha", 20) + column(230, 110, "beta", 20)
        items += column(410, 110, "gamma", 20)
        items.append(
            (150, 740, "Published by the example society for its members.", "Times-Roman", 9)
        )
        text = text_of(html_of(make_pdf([items])))
        positions = [text.index(marker) for marker in ("alpha19", "beta0", "beta19", "gamma0")]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(text.index("Three Columns"), text.index("alpha0"))

    def test_equations_and_tables_are_shown_as_images(self) -> None:
        items = body_lines(72, BODY)
        items.append((250, 120, "E = m c + x + y", "Times-Italic", 10))
        items += body_lines(150, BODY)
        items += [
            (72, 200, "Cluster", "Times-Bold", 10),
            (220, 200, "Median", "Times-Bold", 10),
            (320, 200, "Tail", "Times-Bold", 10),
        ]
        for row, values in enumerate((("east", "12.5", "40.1"), ("west", "11.0", "38.7"))):
            for x, value in zip((72, 220, 320), values, strict=True):
                items.append((x, 214 + row * 12, value, "Times-Roman", 10))
        items += body_lines(260, BODY)
        article = extract_pdf_article(make_pdf([items]))
        doc = etree.fromstring(article.html_content)
        self.assertEqual(len(doc.xpath("//div[@class='figure']/img")), 2)
        text = text_of(doc)
        for fragment in ("E = m c", "Median", "40.1", "Cluster"):
            self.assertNotIn(fragment, text)
        self.assertEqual(len(article.images), 2)

    def test_sideways_margin_stamps_are_ignored(self) -> None:
        items = body_lines(100, BODY) + body_lines(150, BODY)
        items.append(
            ("turned", 30, 500, "arXiv:2401.00001v1 [cs.DC]", "Times-Roman", 16, (0, 1, -1, 0))
        )
        text = text_of(html_of(make_pdf([items])))
        self.assertNotIn("arXiv", text)
        self.assertIn(" ".join(BODY), text)

    def test_rotated_page_with_upright_text_reflows(self) -> None:
        # Text drawn a quarter turn counterclockwise reads upright once /Rotate 90 applies.
        turn = (0, 1, -1, 0)
        items = [
            ("turned", 300 + i * 12, 400, text, "Times-Roman", 10, turn)
            for i, text in enumerate(BODY)
        ]
        text = text_of(html_of(make_pdf([items], rotations={0: 1})))
        self.assertIn(" ".join(BODY), text)

    def test_page_without_a_text_layer_becomes_one_image(self) -> None:
        scan = [("rect", 80, 80, 450, 20), ("rect", 80, 120, 430, 20), ("rect", 80, 160, 300, 200)]
        article = extract_pdf_article(make_pdf([body_lines(100, BODY), scan]))
        doc = etree.fromstring(article.html_content)
        self.assertEqual(len(doc.xpath("//div[@class='figure']")), 1)

    def test_numbered_items_form_a_list_rather_than_headings(self) -> None:
        items = body_lines(72, BODY)
        steps = ["1. Measure Every Queue", "2. Compare The Tails", "3. Tune The Batches"]
        items += [(72, 120 + i * 12, step, "Times-Roman", 10) for i, step in enumerate(steps)]
        items += body_lines(170, BODY)
        doc = html_of(make_pdf([items]))
        self.assertEqual(doc.xpath("//h1|//h2|//h3|//h4"), [])
        self.assertEqual(
            [" ".join("".join(li.itertext()).split()) for li in doc.xpath("//ul/li")], steps
        )

    def test_footnotes_follow_the_paragraph_they_interrupt(self) -> None:
        first = body_lines(600, BODY[:2]) + [
            (72, 624, "and its tail latency is the subject of this work", "Times-Roman", 10),
            (304, 623, "1", "Times-Roman", 6),
            (72, 700, "1 Measured over six months of production traffic.", "Times-Roman", 8),
        ]
        second = [
            (72, 72, "which continues after the page break as one sentence.", "Times-Roman", 10)
        ]
        second += body_lines(100, BODY)
        doc = html_of(make_pdf([first, second]))
        paragraphs = [" ".join("".join(p.itertext()).split()) for p in doc.xpath("//p")]
        self.assertIn("this work1 which continues after the page break", paragraphs[0])
        self.assertEqual(doc.xpath("//p[1]/sup/text()"), ["1"])
        self.assertEqual(doc.xpath("//p[@class='footnote']/text()")[0][:12], "1 Measured o")
        self.assertLess(paragraphs.index(doc.xpath("string(//p[@class='footnote'])")), 2)

    def test_metadata_title_is_used_only_when_the_document_shows_it(self) -> None:
        word = _Word("Measuring", 72, 160, 72, 90, 18, False, True)
        line = _Line(
            0, [word, _Word("Latency", 165, 240, 72, 90, 18, False, True)], 72, 240, 72, 90
        )
        page = _Page(0, WIDTH, HEIGHT, [], lines=[line])
        self.assertEqual(
            _pdf_title({"Title": "Measuring latency"}, [page], ""), "Measuring latency"
        )
        self.assertEqual(_pdf_title({"Title": "rfeet.qrk"}, [page], ""), "Measuring Latency")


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
