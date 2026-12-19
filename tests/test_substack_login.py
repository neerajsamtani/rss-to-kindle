import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from click.testing import CliRunner
from dotenv import dotenv_values

from rss_to_kindle.cli import main


class SubstackLoginTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.enterContext(self.runner.isolated_filesystem())
        self.env = Path(".env")
        self.future = int(time.time()) + 60 * 86400
        self.past = int(time.time()) - 1

    def login(self, cookies, *args):
        with (
            patch("browser_cookie3.chrome", return_value=cookies),
            patch(
                "rss_to_kindle.cli.load_feeds",
                return_value=[
                    "https://daily.example/feed",
                    "https://weekly.example/feed",
                    "https://writer.substack.com/feed",
                ],
            ),
        ):
            return self.runner.invoke(main, ["substack-login", "--from-browser", "chrome", *args])

    def session(self, expires):
        return SimpleNamespace(
            name="substack.sid", domain=".substack.com", value="browser-session", expires=expires
        )

    def test_new_session_prunes_expired_publications_and_retains_valid_ones(self):
        saved = {
            "daily.example": {"value": "stale-secret", "expires": self.past},
            "weekly.example": {"value": "saved-secret", "expires": self.future},
        }
        self.env.write_text(f"OTHER=keep\nSUBSTACK_CONNECT_COOKIES={json.dumps(saved)}\n")
        result = self.login([self.session(self.future)], "--print")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("substack.com — Imported from chrome", result.output)
        self.assertIn("daily.example — No cookie found", result.output)
        self.assertIn("weekly.example — Kept from .env", result.output)
        self.assertIn("1 imported · 1 kept · 1 missing", result.output)
        self.assertNotIn("writer.substack.com", result.output)
        self.assertNotIn("stale-secret", result.output)
        values = dotenv_values(self.env)
        self.assertEqual(values["OTHER"], "keep")
        self.assertEqual(
            json.loads(values["SUBSTACK_CONNECT_COOKIES"]),
            {"weekly.example": saved["weekly.example"]},
        )
        for key in ("SUBSTACK_SESSION_COOKIE", "SUBSTACK_CONNECT_COOKIES"):
            self.assertIn(f"{key}\n{values[key]}", result.output)

    def test_expired_session_and_publications_removed_even_on_failed_import(self):
        expired = {"value": "old-secret", "expires": self.past}
        self.env.write_text(
            f"SUBSTACK_SESSION_COOKIE={json.dumps(expired)}\n"
            f"SUBSTACK_CONNECT_COOKIES={json.dumps({'daily.example': expired})}\n"
        )
        result = self.login([self.session(self.past)], "--print")
        self.assertNotEqual(result.exit_code, 0)
        self.assertNotIn("old-secret", result.output)
        self.assertNotIn("browser-session", result.output)
        self.assertNotIn("old-secret", self.env.read_text())
        self.assertIn("0 imported · 0 kept · 3 missing", result.output)

    def test_refresh_publication_and_keep_session_without_printing_either(self):
        self.env.write_text(
            'SUBSTACK_SESSION_COOKIE={"value":"saved-session"}\n'
            'SUBSTACK_CONNECT_COOKIES={"daily.example":{"value":"old"}}\n'
        )
        cookie = SimpleNamespace(
            name="connect.sid", domain=".daily.example", value="updated-secret", expires=None
        )
        result = self.login([cookie])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("daily.example — Imported from chrome · unknown expiry", result.output)
        self.assertIn("substack.com — Kept from .env", result.output)
        self.assertNotIn("updated-secret", result.output)
        self.assertNotIn("saved-session", result.output)
        self.assertIn("updated-secret", self.env.read_text())

    def test_first_run_never_exports_template_or_unrelated_cookies(self):
        Path(".env.example").write_text(
            "SUBSTACK_SESSION_COOKIE=\n"
            'SUBSTACK_CONNECT_COOKIES={"example.com":{"value":"placeholder"}}\n'
        )
        wrong = self.session(self.future)
        wrong.domain = "notsubstack.com"
        wrong.value = "unrelated"
        result = self.login([self.session(None), wrong], "--print")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("placeholder", result.output + self.env.read_text())
        self.assertNotIn("unrelated", result.output + self.env.read_text())

    def test_malformed_local_json_is_not_overwritten(self):
        original = "SUBSTACK_CONNECT_COOKIES=broken-private-data\n"
        self.env.write_text(original)
        result = self.login([self.session(None)], "--print")
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(self.env.read_text(), original)
        self.assertNotIn("broken-private-data", result.output)
