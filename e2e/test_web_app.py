"""Self-hosted Flask app against dev/web_server.py, on each configured device."""

from playwright.sync_api import expect

from .support import Server, per_device

servers: dict[str, Server] = {}


def setUpModule():
    servers["owner"] = Server("dev.web_server", "--worker-delay", "0.2", ready="api/health")
    servers["intruder"] = Server(
        "dev.web_server", "--login", "intruder@example.test", ready="api/health"
    )


def tearDownModule():
    for server in servers.values():
        server.stop()


class WebAppTests:
    def test_owner_sends_an_article(self):
        page = self.new_page()
        page.goto(servers["owner"].url)
        page.fill("#article-url", "https://example.org/web-essay")
        page.click("#submit-button")
        expect(page.locator("#current-job .status-pill")).to_have_text("Sent")
        expect(page.locator("#current-job")).to_contain_text("Simulated: web-essay")
        self.assert_fits_width(page)
        self.shot(page, "sent")

    def test_failures_are_reported(self):
        page = self.new_page()
        page.goto(servers["owner"].url)
        page.fill("#article-url", "https://example.org/fail")
        page.click("#submit-button")
        expect(page.locator("#current-job .status-pill")).to_have_text("Failed")

    def test_other_logins_are_forbidden(self):
        page = self.new_page()
        response = page.goto(servers["intruder"].url)
        self.assertEqual(response.status, 403)


per_device(WebAppTests, globals())
