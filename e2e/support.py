"""Shared browser, dev server and viewport helpers for the end-to-end suite."""

import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from playwright.sync_api import Browser, Page, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = Path(os.environ.get("E2E_ARTIFACTS", ROOT / ".e2e-artifacts"))


def devices(playwright) -> dict[str, dict]:
    available = {
        "desktop": {"viewport": {"width": 1440, "height": 900}},
        "mobile": playwright.devices["Pixel 7"],
        "small": playwright.devices["iPhone SE"],
    }
    chosen = os.environ.get("E2E_DEVICES", "desktop,mobile").split(",")
    return {name: available[name] for name in chosen}


DEVICE_NAMES = os.environ.get("E2E_DEVICES", "desktop,mobile").split(",")


class Server:
    """A dev server subprocess on a free loopback port."""

    def __init__(self, module: str, *args: str, ready: str = "/"):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        # A pipe nobody reads fills up with request logs and then blocks the server.
        self.errors = tempfile.TemporaryFile()
        self.process = subprocess.Popen(
            [sys.executable, "-m", module, "--port", str(self.port), *args],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=self.errors,
        )
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(self.url + ready.lstrip("/"), timeout=1)
                return
            except urllib.error.HTTPError:
                return  # Up, even if this path refuses the request.
            except OSError:
                if self.process.poll() is not None or time.monotonic() > deadline:
                    self.errors.seek(0)
                    raise RuntimeError(
                        f"{module} did not start:\n{self.errors.read().decode()}"
                    ) from None
                time.sleep(0.2)

    def post(self, path: str) -> None:
        urllib.request.urlopen(urllib.request.Request(self.url + path, method="POST"))

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(10)
        self.errors.close()


class BrowserCase(unittest.TestCase):
    """Runs each test once per device; subclasses set ``device`` via ``per_device``."""

    device = ""
    _playwright = None
    _browser: Browser | None = None

    @classmethod
    def setUpClass(cls):
        cls._playwright = sync_playwright().start()
        cls._browser = cls._playwright.chromium.launch(headless=not os.environ.get("E2E_HEADED"))
        cls.device_options = devices(cls._playwright)[cls.device]

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._playwright.stop()

    def new_page(self, **options) -> Page:
        context = self._browser.new_context(**self.device_options, **options)
        context.set_default_timeout(10_000)
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept())
        return page

    def shot(self, page: Page, step: str) -> None:
        """Save a full-page screenshot an agent can open to inspect the layout."""
        name = re.sub(r"\W+", "-", self._testMethodName.removeprefix("test_"))
        path = ARTIFACTS / self.device / f"{name}--{step}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path, full_page=True)

    def assert_fits_width(self, page: Page) -> None:
        overflow = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        self.assertLessEqual(overflow, 0, f"Page scrolls horizontally by {overflow}px")


def per_device(mixin: type, namespace: dict) -> None:
    """Create one TestCase per configured device, e.g. LibraryTests_mobile."""
    for name in DEVICE_NAMES:
        title = f"{mixin.__name__}_{name}"
        namespace[title] = type(
            title, (mixin, BrowserCase), {"device": name, "__module__": namespace["__name__"]}
        )
