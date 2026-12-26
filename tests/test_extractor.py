import unittest
from base64 import b64encode
from io import BytesIO
from tempfile import NamedTemporaryFile
from unittest.mock import patch
from zipfile import ZipFile

from lxml import etree, html
from PIL import Image

from rss_to_kindle.extractor import _simplify_headers, extract_article
from rss_to_kindle.kindle import build_epub
from rss_to_kindle.svg import render_svg

URL = "https://example.com/posts/shipping/"
PROSE = (
    "Building and publishing require practice, patience, and persistence. "
    "This paragraph supplies enough article text for readability to select the main content. "
)
# Reduced reproduction of the markup in seangoedecke.com/grit-your-teeth-and-ship-it/.
PAGE = f"""<html><head><title>Shipping</title></head><body>
<nav class="menu"><ul><li><a href="/home">Home</a></li></ul></nav>
<article><section><p>{PROSE * 3}</p>
<h3 id="writing">Writing<a href="#writing" class="heading-anchor after">
<svg width="16" height="16"><path d="M0 0" /></svg></a></h3>
<p>Examples that readers liked:</p>
<ul><li><a href="/one">The first example of a popular post</a></li>
<li><a href="/two">The second example of a popular post</a></li>
<li><a href="/three">The third example of a popular post</a></li></ul>
<p>Examples that readers overlooked:</p>
<ul><li><a href="/four">The first overlooked example post</a></li>
<li><a href="/five">The second overlooked example post</a></li>
<li><a href="/six">The third overlooked example post</a></li></ul>
<p>{PROSE}A supporting note<sup id="fnref-1"><a href="#fn-1"
class="footnote-ref">1</a></sup> continues here.</p>
<div class="footnotes"><hr><ol><li id="fn-1"><p>A writer can misjudge which
of their works readers will enjoy, even after years of experience.</p>
<a href="#fnref-1" class="footnote-backref">↩</a></li></ol></div>
<p>{PROSE * 3}</p></section></article>
<footer class="footer"><ul><li>Footer navigation</li></ul></footer>
</body></html>"""


class ExtractionTests(unittest.TestCase):
    def test_article_survives_epub_conversion(self) -> None:
        article = extract_article(PAGE, url=URL)
        with patch("rss_to_kindle.kindle._download_cover_image", return_value=None):
            data = build_epub(article)
        with ZipFile(BytesIO(data)) as book:
            chapter = book.read("EPUB/article.xhtml")
        etree.fromstring(chapter)  # EPUB chapter must remain well-formed XML.
        doc = html.fromstring(chapter)
        self.assertEqual(len(doc.xpath("//ul/li")), 6)
        self.assertEqual(doc.xpath('//h3[@id="writing"]/text()'), ["Writing"])
        self.assertFalse(doc.xpath("//svg"))
        self.assertFalse(doc.xpath("//*[@data-kindle-preserved]"))
        self.assertIn("A writer can misjudge", doc.text_content())
        self.assertEqual(doc.xpath("//sup/a/@href"), ["#fn-1"])
        self.assertEqual(doc.xpath('//*[@id="fn-1"]//a/@href'), ["#fnref-1"])
        self.assertEqual(
            doc.xpath("//ul/li/a/@href"),
            [
                f"https://example.com/{name}"
                for name in ("one", "two", "three", "four", "five", "six")
            ],
        )
        self.assertNotIn("Footer navigation", doc.text_content())
        self.assertNotIn("Home", doc.text_content())

    def test_nested_short_lists_and_note_roles(self) -> None:
        page = PAGE.replace(
            "<p>Examples that readers liked:</p>",
            '<ol start="3"><li>First<ul><li>Nested</li></ul></li><li>Second</li></ol>'
            '<p>A note<a role="doc-noteref" href="#note">2</a>.</p>'
            '<aside role="doc-endnote" id="note">Short note.</aside>',
        )
        doc = html.fromstring(extract_article(page, url=URL).html_content)
        self.assertEqual(doc.xpath('//ol[@start="3"]/li/ul/li/text()'), ["Nested"])
        self.assertEqual(doc.xpath('//*[@id="note"]/text()'), ["Short note."])
        self.assertEqual(doc.xpath('//a[@role="doc-noteref"]/@href'), ["#note"])

    def test_heading_cleanup_keeps_text_links_and_content_images(self) -> None:
        raw = """<div><h2 class="header-anchor-post" id="section">Before
        <span><span class="header-anchor-parent"><button>Copy</button></span>After</span>
        <a href="/reference">Reference</a><a href="#section"><img src="icon.png"></a>Tail
        </h2><p><img src="diagram.png"><svg width="100"></svg></p></div>"""
        doc = html.fromstring(_simplify_headers(raw))
        self.assertIn("After", doc.text_content())
        self.assertIn("Tail", doc.text_content())
        self.assertNotIn("Copy", doc.text_content())
        self.assertEqual(doc.xpath("//h2/@id"), ["section"])
        self.assertEqual(doc.xpath("//a/@href"), ["/reference"])
        self.assertEqual(doc.xpath("//img/@src"), ["diagram.png"])
        self.assertEqual(len(doc.xpath("//svg")), 1)

    def test_preserved_markup_is_cleaned(self) -> None:
        page = PAGE.replace("The first example", "<script>alert(1)</script>The first example")
        doc = html.fromstring(extract_article(page).html_content)
        self.assertFalse(doc.xpath("//script"))
        self.assertEqual(len(doc.xpath("//ul/li")), 6)

    def test_elements_kindle_cannot_reflow_are_replaced(self) -> None:
        page = f"""<html><head><title>Media</title>
        <meta property="article:published_time" content="2026-08-11T00:00:00+00:00"></head>
        <body><article>
        <figure><figcaption>Audio version</figcaption><audio controls>
        <source src="media/post.mp3" type="audio/mpeg"><a href="media/post.mp3">Download</a>
        </audio></figure><p>{PROSE * 3}</p>
        <p>Before <video src="/clip.mp4"></video> after</p>
        <p>Icon <svg width="16"><title>Star</title><path d="M0 0"></path></svg> tail</p>
        <details open><summary>Common objection</summary>Loose text<p>The answer.</p>
        <details><summary>Nested</summary><p>Inner answer.</p></details></details>
        <p>{PROSE * 3}</p></article></body></html>"""
        article = extract_article(page, url=URL)
        self.assertEqual(article.published, "August 11, 2026")
        doc = html.fromstring(article.html_content)
        self.assertFalse(
            doc.xpath("//audio | //video | //source | //svg | //details | //summary"),
        )
        self.assertEqual(
            doc.xpath("//a/@href"),
            ["https://example.com/posts/shipping/media/post.mp3", "https://example.com/clip.mp4"],
        )
        text = " ".join(doc.text_content().split())
        self.assertIn("Audio versionListen to the audio", text)
        self.assertIn("Before Watch the video after", text)
        self.assertIn("Icon tail", text)
        self.assertEqual(
            doc.xpath('//div[@class="summary"]/text()'), ["Common objection", "Nested"]
        )
        body = doc.xpath('//div[@class="summary"]/following-sibling::div')[0]
        self.assertEqual(body.get("class"), "details-body")
        self.assertEqual(
            body.text_content().split(), "Loose textThe answer. NestedInner answer.".split()
        )

    def test_inline_drawings_become_images(self) -> None:
        page = f"""<html><head><title>Drawings</title>
        <style>:root {{ --ink: #ff0000 }} .box {{ fill: var(--ink) }}</style></head>
        <body><svg style="display:none"><symbol id="dot" viewBox="0 0 10 10">
        <circle cx="5" cy="5" r="5" fill="blue"></circle></symbol></svg>
        <article><p>{PROSE * 3}</p>
        <div><div><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100"
        aria-label="Request flow"><rect class="box" width="100" height="100"></rect>
        <use href="#dot" x="100" width="100" height="100"></use></svg></div></div>
        <p>{PROSE * 3}</p>
        <svg viewBox="0 0 900 90" aria-label="Unsupported labels"><foreignObject width="90"
        height="90"><div>Mermaid label</div></foreignObject></svg>
        <p>Read <a href="/more">more <svg viewBox="0 0 512 512"><path d="M0 0h512v512z"></path>
        </svg></a></p></article></body></html>"""
        article = extract_article(page, url=URL)
        doc = html.fromstring(article.html_content)
        self.assertFalse(doc.xpath("//svg | //*[@data-kindle-svg]"))
        [img] = doc.xpath("//img")
        self.assertEqual((img.get("alt"), img.get("width")), ("Request flow", "200"))
        [data] = article.images.values()
        self.assertEqual(img.get("src"), f"images/{next(iter(article.images))}")
        picture = Image.open(BytesIO(data)).convert("RGB")
        self.assertEqual(picture.size, (400, 200))
        self.assertEqual(picture.getpixel((100, 100)), (255, 0, 0))
        self.assertEqual(picture.getpixel((300, 100)), (0, 0, 255))
        self.assertIn("[Diagram not shown: Unsupported labels]", doc.text_content())
        with patch("rss_to_kindle.kindle._download_cover_image", return_value=None):
            book = ZipFile(BytesIO(build_epub(article)))
        self.assertIn('media-type="image/png"', book.read("EPUB/content.opf").decode())

    def test_formulas_scale_with_text_and_are_not_repeated(self) -> None:
        page = PAGE.replace(
            "A supporting note",
            """<mjx-container><svg style="vertical-align: -0.5ex" width="4ex" height="2ex"
            viewBox="0 0 40 20" aria-hidden="true"><path d="M0 0h20v20z"></path></svg>
            <mjx-assistive-mml><math><mi>duplicated</mi></math></mjx-assistive-mml>
            </mjx-container>A supporting note""",
        )
        doc = html.fromstring(extract_article(page).html_content)
        self.assertEqual(doc.xpath("//img/@style"), ["width: 2.00em; vertical-align: -0.5ex"])
        self.assertNotIn("duplicated", doc.text_content())

    def test_renderer_never_reads_local_files(self) -> None:
        buffer = BytesIO()
        Image.new("RGB", (10, 10), "red").save(buffer, "PNG")
        with NamedTemporaryFile(suffix=".png") as secret:
            secret.write(buffer.getvalue())
            secret.flush()
            nested = f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><image href="{secret.name}" width="10" height="10"/></svg>'
            encoded = b64encode(nested.encode()).decode()
            for href in (
                secret.name,
                f"file://{secret.name}",
                f"data:image/svg+xml;base64,{encoded}",
            ):
                drawing = f"""<svg xmlns="http://www.w3.org/2000/svg"
                xmlns:xlink="http://www.w3.org/1999/xlink" width="100" height="100">
                <image xlink:href="{href}" width="100" height="100"/></svg>"""
                self.assertIsNone(render_svg(drawing.encode()))

    def test_broken_drawings_are_skipped(self) -> None:
        for data in (
            b"",
            b"<svg",
            b"<html><svg/></html>",
            b'<svg xmlns="http://www.w3.org/2000/svg"/>',
        ):
            self.assertIsNone(render_svg(data))

    def test_unrecognized_dates_are_left_alone(self) -> None:
        page = PAGE.replace("</head>", '<meta name="date" content="Spring 2026"></head>')
        self.assertEqual(extract_article(page).published, "Spring 2026")


if __name__ == "__main__":
    unittest.main()
