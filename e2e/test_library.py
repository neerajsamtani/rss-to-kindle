"""AWS library client against dev/library_server.py, on each configured device."""

import re

from playwright.sync_api import Page, expect

from .support import Server, per_device

server: Server


def setUpModule():
    global server
    server = Server("dev.library_server", "--worker-delay", "0.3", ready="dev/state")


def tearDownModule():
    server.stop()


class LibraryTests:
    def setUp(self):
        server.post("dev/reset")

    def sign_in(self, persona: str, page: Page | None = None) -> Page:
        page = page or self.new_page()
        page.goto(server.url)
        page.click("#enter")
        page.click(f"#persona-{persona}")
        return page

    def first_card(self, page: Page):
        return page.locator("#rows .job-card").first

    def test_owner_library_pages_and_fits(self):
        page = self.sign_in("owner")
        expect(page.locator("#workspace")).to_be_visible()
        expect(page.locator("#rows .job-card")).to_have_count(30)
        self.assert_fits_width(page)
        self.shot(page, "library")
        page.click("#more")
        expect(page.locator("#rows .job-card")).to_have_count(36)
        page.select_option("#filter", "problems")
        expect(page.locator("#rows .job-card")).to_have_count(3)

    def test_submitted_link_reaches_ready(self):
        page = self.sign_in("owner")
        page.fill("#link", "https://example.org/essay")
        page.click("#send")
        expect(page.locator("#notice")).to_contain_text("Request accepted")
        expect(self.first_card(page).locator(".status-pill")).to_have_text("ready")
        expect(self.first_card(page)).to_contain_text("Simulated: essay")
        page.fill("#link", "https://example.org/fail")
        page.click("#send")
        expect(self.first_card(page).locator(".status-pill")).to_have_text("failed")
        self.shot(page, "after-submit")

    def test_pdf_upload_and_download(self):
        page = self.sign_in("owner")
        page.set_input_files(
            "#file", {"name": "paper.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-1.4\n"}
        )
        page.click("#upload")
        expect(self.first_card(page)).to_contain_text("upload")
        expect(self.first_card(page).locator(".status-pill")).to_have_text("ready")
        with page.expect_download() as download:
            self.first_card(page).get_by_role("button", name="Download").click()
        self.assertTrue(download.value.suggested_filename.endswith(".epub"))

    def test_feeds_can_be_added_checked_paused_and_removed(self):
        page = self.sign_in("owner")
        page.click("#feeds")
        expect(page.locator("#rows .job-card")).to_have_count(2)
        page.fill("#feed", "https://news.example.test/feed")
        page.get_by_role("button", name="Add feed").click()
        card = self.first_card(page)
        expect(card).to_contain_text("news.example.test")
        card.get_by_role("button", name="Check now").click()
        expect(page.locator("#notice")).to_contain_text("Feed check queued")
        card.get_by_role("button", name="Pause").click()
        expect(card).to_contain_text("Paused")
        self.assert_fits_width(page)
        self.shot(page, "feeds")
        card.get_by_role("button", name="Remove").click()
        expect(page.locator("#rows .job-card")).to_have_count(2)

    def test_owner_saves_settings_and_invites_readers(self):
        page = self.sign_in("owner")
        page.click("#settings")
        expect(page.locator("#members")).to_be_visible()
        page.check("#automatic")
        page.get_by_role("button", name="Save settings").click()
        expect(page.locator("#saved")).to_have_text("Settings saved.")
        page.fill("#invite-email", "friend@example.test")
        page.get_by_role("button", name="Add reader").click()
        expect(page.locator("#invited")).to_contain_text("friend@example.test")
        self.assert_fits_width(page)
        self.shot(page, "settings")

    def test_reader_has_a_private_library_without_invitations(self):
        page = self.sign_in("reader")
        expect(page.locator("#rows .job-card")).to_have_count(2)
        page.click("#settings")
        expect(page.locator("#reader")).to_have_text("reader@example.test")
        expect(page.locator("#members")).to_be_hidden()

    def test_uninvited_account_is_rejected_at_sign_in(self):
        page = self.sign_in("stranger")
        expect(page.locator("#notice")).to_contain_text("Sign-in didn’t finish")
        expect(page.locator("#welcome")).to_be_visible()
        self.shot(page, "rejected")

    def test_revoked_reader_is_signed_out(self):
        page = self.sign_in("revoked")
        expect(page.locator("#notice")).to_contain_text("Session expired")
        expect(page.locator("#workspace")).to_be_hidden()

    def test_expired_session_returns_to_sign_in(self):
        page = self.sign_in("owner")
        expect(page.locator("#workspace")).to_be_visible()
        # Let the Feeds and Settings prefetches finish so the expiry hits the submission.
        page.wait_for_load_state("networkidle")
        server.post("dev/expire")
        page.fill("#link", "https://example.org/late")
        page.click("#send")
        expect(page.locator("#notice")).to_contain_text("Session expired")
        expect(page.locator("#welcome")).to_be_visible()

    def test_sign_out_and_back_in(self):
        page = self.sign_in("owner")
        expect(page.locator("#account")).to_be_visible()
        page.click("#account")
        expect(page.locator("#welcome")).to_be_visible()
        self.assert_fits_width(page)
        self.shot(page, "signed-out")
        self.sign_in("reader", page)
        expect(page.locator("#rows .job-card")).to_have_count(2)

    def test_shared_link_is_prefilled_after_sign_in(self):
        page = self.new_page()
        page.goto(server.url + "?url=https%3A%2F%2Fexample.org%2Fshared")
        page.click("#enter")
        page.click("#persona-owner")
        expect(page.locator("#link")).to_have_value("https://example.org/shared")
        expect(page).to_have_url(re.compile(r"/$"))


per_device(LibraryTests, globals())
