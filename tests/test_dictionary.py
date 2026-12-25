import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from lxml import etree

from rss_to_kindle.dictionary import characters as extraction
from rss_to_kindle.dictionary import pipeline
from rss_to_kindle.dictionary.compiler import entries, lookup_key, write_sources
from rss_to_kindle.dictionary.epub import SECTION_CHARS, Book, BookError, read_book, retitle
from rss_to_kindle.dictionary.models import Character

STRANGER = Character(("Stranger",), ("Hooded traveller.",), ("Aldric",))


def epub(documents: dict[str, str], extra: dict[str, str] | None = None) -> bytes:
    items = "".join(f'<item id="i{i}" href="{n}"/>' for i, n in enumerate(documents))
    refs = "".join(f'<itemref idref="i{i}"/>' for i in range(len(documents)))
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OPS/book.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "OPS/book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf"><metadata '
            'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Tale</dc:title>'
            f"<dc:language>en-GB</dc:language></metadata><manifest>{items}</manifest>"
            f"<spine>{refs}</spine></package>",
        )
        for name, body in documents.items():
            archive.writestr(f"OPS/{name}", f"<html><body>{body}</body></html>")
        for name, content in (extra or {}).items():
            archive.writestr(name, content)
    return buffer.getvalue()


def update(**fields) -> dict:
    return {"who": "", "names": [], "identity": [], **fields}


class EpubTests(unittest.TestCase):
    def test_reads_blocks_in_order(self) -> None:
        book = read_book(
            epub(
                {
                    "a.xhtml": "<h1>One</h1><p><span>T</span>he <i>sea</i>.<br/>Salt.</p>",
                    "c.xhtml": "<div>loose<p>inner</p>tail</div><script>no</script>",
                }
            )
        )
        self.assertEqual((book.title, book.language), ("Tale", "en"))
        self.assertEqual(book.sections[0], "One\n\nThe sea. Salt.\n\nloose\n\ninner\n\ntail")

    def test_long_text_is_split_without_loss(self) -> None:
        paragraph = "x" * (SECTION_CHARS - 10)
        book = read_book(epub({"a.xhtml": f"<p>{paragraph}</p>" * 4}))
        self.assertEqual(book.sections, [paragraph] * 4)

    def test_retitling_changes_only_the_title(self) -> None:
        original = epub({"a.xhtml": "<p>Text.</p>"}, {"mimetype": "application/epub+zip"})
        changed = retitle(original, "Salt & <Sea>")
        self.assertEqual(read_book(changed).title, "Salt & <Sea>")
        with (
            zipfile.ZipFile(BytesIO(original)) as before,
            zipfile.ZipFile(BytesIO(changed)) as after,
        ):
            self.assertEqual(before.namelist(), after.namelist())
            for old, new in zip(before.infolist(), after.infolist(), strict=True):
                self.assertEqual(old.compress_type, new.compress_type)
                if not old.filename.endswith(".opf"):
                    self.assertEqual(before.read(old), after.read(new))
        with patch("rss_to_kindle.dictionary.epub.MAX_UNPACKED_BYTES", 10):
            with self.assertRaises(BookError):
                retitle(original, "X")

    def test_unusable_files_are_rejected(self) -> None:
        for data in (
            b"not a zip",
            epub({"a.xhtml": ""}),
            epub({"a.xhtml": "<p>x</p>"}, {"META-INF/rights.xml": "<r/>"}),
        ):
            with self.assertRaises(BookError):
                read_book(data)
        with patch("rss_to_kindle.dictionary.epub.MAX_TEXT_BYTES", 600):
            with self.assertRaises(BookError):
                read_book(epub({"a.xhtml": "<p>" + "x" * 1000 + "</p>"}))


class ExtractionTests(unittest.TestCase):
    TEXT = "“Elias’s lamp,” said Mara Vance, the harbour pilot."

    def test_only_quoted_facts_and_present_names_survive(self) -> None:
        result = extraction.merge(
            [],
            self.TEXT,
            [
                update(
                    names=["Mara Vance", "The Traitor"],
                    identity=[
                        {"text": "Harbour pilot.", "quote": "the harbour pilot"},
                        {"text": "Secret traitor.", "quote": "she betrays them all"},
                    ],
                ),
                update(names=["Nobody"]),
            ],
        )
        self.assertEqual(result, [Character(("Mara Vance",), ("Harbour pilot.",))])

    def test_later_names_and_descriptions_stay_out_of_the_introduction(self) -> None:
        fact = {"text": "Mother of Elias.", "quote": "the harbour pilot"}
        known = [Character(("Mara",), ("A stranger.",))]
        result = extraction.merge(
            known, self.TEXT, [update(who="Mara", names=["Mara Vance"], identity=[fact])]
        )
        self.assertEqual(result, [Character(("Mara",), ("A stranger.",), ("Mara Vance",))])
        # The same goes for someone whose first description was dropped.
        result = extraction.merge(
            [Character(("Mara",), ())],
            self.TEXT,
            [update(who="Mara", names=["Mara Vance"], identity=[fact])],
        )
        self.assertEqual(result, [Character(("Mara",), ("Mother of Elias.",), ("Mara Vance",))])

    def test_updates_go_to_the_entry_with_that_name(self) -> None:
        known = [
            Character(("Elias", "Vance"), ("Seller.",)),
            Character(("Mara Vance", "Vance"), ("Pilot.",)),
        ]
        result = extraction.merge(
            known, self.TEXT, [update(who="MARA VANCE", names=["Elias", "Mara"])]
        )
        self.assertEqual(result[0], known[0])
        # "Elias" already belongs to someone else, so it can't become an alias of Mara.
        self.assertEqual(result[1].aliases, ("Mara",))

    def test_lowercase_description_is_not_part_of_a_name(self) -> None:
        result = extraction.merge(
            [], "It was acting captain Mara Vance.", [update(who="acting captain Mara Vance")]
        )
        self.assertEqual(result[0].names, ("Mara Vance",))

    def test_unnamed_people_are_left_out(self) -> None:
        self.assertEqual(extraction.merge([], "The captain left.", [update(who="the captain")]), [])

    def test_openrouter_retries_then_reports_failure(self) -> None:
        good = {"choices": [{"message": {"content": '{"characters": []}'}}], "usage": {"cost": 2}}
        odd = {"choices": [{"message": {"content": '{"characters": [{"who": "X"}]}'}}]}
        answers = [
            httpx.Response(429),
            httpx.Response(200, json=odd),
            httpx.Response(200, json=good),
        ]
        costs: list[float] = []
        with (
            patch.object(extraction.time, "sleep"),
            patch.object(extraction.httpx, "post", side_effect=answers) as post,
        ):
            self.assertEqual(
                extraction.openrouter("k", "m", costs.append)("s", "u"), {"characters": []}
            )
            self.assertEqual(post.call_args.kwargs["json"]["provider"]["data_collection"], "deny")
            self.assertEqual(costs, [0, 2])
            post.side_effect = [httpx.Response(401)]
            with self.assertRaises(extraction.ModelError):
                extraction.openrouter("k", "m")("s", "u")
            post.side_effect = httpx.ConnectError("down")
            with self.assertRaises(extraction.ModelError):
                extraction.openrouter("k", "m")("s", "u")

    def test_interrupted_extraction_resumes(self) -> None:
        book = Book("T", "en", [f"Ann{i} waved." for i in range(3)])
        seen: list[int] = []

        def complete(system: str, user: str) -> dict:
            section = next(i for i in range(3) if f"Ann{i} waved" in user)
            if section == 1 and not seen.count(1):
                seen.append(1)
                raise extraction.ModelError("down")
            seen.append(section)
            name = f"Ann{section}"
            fact = {"text": "Waves.", "quote": f"{name} waved"}
            return {"characters": [update(who=name, identity=[fact] if section else [])]}

        saved: list[str] = []
        with self.assertRaises(extraction.ModelError):
            pipeline.extract(book, "m", complete, None, saved.append)
        result = pipeline.extract(book, "m", complete, saved[-1], saved.append)
        self.assertEqual(seen, [0, 1, 1, 2])
        # Ann0 was never described, so she can't be shown.
        self.assertEqual([c.names for c in result], [("Ann1",), ("Ann2",)])

    def test_cache_round_trip(self) -> None:
        cast = [STRANGER, Character(("X",), ())]
        self.assertEqual(pipeline.load(pipeline.dump(cast, 4, "m"), "m"), (cast, 4))
        self.assertEqual(pipeline.load(pipeline.dump(cast, 4, "m"), "other"), ([], 0))


class CompilerTests(unittest.TestCase):
    def test_later_names_are_only_lookup_labels(self) -> None:
        html = entries([STRANGER])
        self.assertEqual(html.count("<idx:entry "), 1)
        self.assertEqual(html.count("Aldric"), 1)
        self.assertIn('<idx:iform value="Aldric"/>', html)

    def test_lookup_key_follows_kindle_folding(self) -> None:
        for left, right in [
            ("Zoë", "zoe"),
            ("O’Dell", "O'Dell"),
            ("Jean-Luc", "jeanluc"),
            ("Elias’s", "ELIAS"),
            ("Æthel", "aethel"),
        ]:
            self.assertEqual(lookup_key(left), lookup_key(right))
        self.assertNotEqual(lookup_key("Elias Vance"), lookup_key("Elias"))

    def test_later_shared_surname_is_not_given_away(self) -> None:
        html = entries(
            [
                Character(("Elizabeth Bennet",), ("Second daughter.",), ("Mrs. Darcy",)),
                Character(("Mr. Darcy",), ("Rich visitor.",)),
                Character(("Ann",), ("Maid.",), ("Ann Hale",)),
                Character(("Tom",), ("Groom.",), ("Tom Hale",)),
            ]
        )
        darcy = next(e for e in html.split("<hr/>") if 'value="Darcy"' in e)
        self.assertNotIn("Elizabeth", darcy)
        self.assertNotIn('value="Hale"', html)
        self.assertIn('value="Ann Hale"', html)

    def test_each_word_of_a_name_works_and_shared_ones_list_everyone(self) -> None:
        html = entries(
            [
                Character(("Captain Elias Vance",), ("Seller.", "Father.")),
                Character(("Mara VANCE",), ("Pilot.", "Mother.")),
            ]
        )
        self.assertEqual(html.count("<idx:entry "), 3)
        self.assertIn('value="Elias"', html)
        self.assertNotIn('value="Captain"', html)
        shared = next(e for e in html.split("<hr/>") if 'value="Vance"' in e)
        self.assertIn("Seller.", shared)
        self.assertIn("Pilot.", shared)
        self.assertNotIn("Mother.", shared)

    def test_bare_title_is_kept_only_without_a_real_name(self) -> None:
        html = entries(
            [
                Character(("Major", "Screening Officer Raeder"), ("Officer.",)),
                Character(("Lord",), ("X.",)),
            ]
        )
        self.assertNotIn("Major", html)
        self.assertNotIn('value="Screening"', html)
        self.assertIn('value="Raeder"', html)
        self.assertIn('value="Lord"', html)

    def test_sources_are_well_formed_and_escaped(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            opf = write_sources(
                Path(temp), "id", "Guide & Co", [Character(('Al "Ace" <X>',), ("A & B < C",))], "en"
            )
            package = etree.parse(opf)
            etree.parse(opf.with_name("entries.html"))
            text = {etree.QName(e).localname: e.text for e in package.iter("{*}*")}
        self.assertEqual(text["title"], "Guide & Co")
        self.assertEqual(text["DictionaryInLanguage"], "en")
        self.assertEqual(text["DefaultLookupIndex"], "characters")

    def test_empty_dictionary_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(ValueError):
            write_sources(Path(temp), "id", "Guide", [], "en")

    def test_filename_is_stable_and_safe(self) -> None:
        self.assertEqual(
            pipeline.filename("Déjà Vu: A/B", "0123456789"),
            "character-guide-d-j-vu-a-b-01234567.mobi",
        )
        self.assertEqual(pipeline.filename("三体", "0123456789"), "character-guide-01234567.mobi")


if __name__ == "__main__":
    unittest.main()
