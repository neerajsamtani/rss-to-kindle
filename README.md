# rss-to-kindle

Monitors RSS feeds, fetches article content, and emails it to a Kindle device as EPUB
attachments. Substack session cookies can be used for paid publications you can access.

## Serverless AWS deployment

[Deploy with AWS CDK](deploy/aws.md) for invite-only Google sign-in and private libraries.
Readers manage their own feeds, Kindle address, mail credentials and Substack access in the
web app. Email and six-hour RSS checks are opt-in for each reader.
It runs independently of the local CLI, Docker service and GitHub Actions fetch schedule.

## Install and configure

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/neerajsamtani/rss-to-kindle.git
cd rss-to-kindle
uv sync
cp .env.example .env
```

For the standalone CLI, set `SENDER_EMAIL`, `SENDER_PASSWORD`, `KINDLE_EMAIL` and
the comma-separated `FEEDS` list in `.env`. Approve the sender in Amazon’s personal
document settings. Gmail uses an [app password](https://myaccount.google.com/apppasswords)
and STARTTLS on port 587. The CLI and self-hosted service still allow custom SMTP
settings. Docker Compose uses `.env.runtime` as described in the [Docker guide](deploy/README.md).

To import Substack cookies later, run `uv run rss-to-kindle substack-login --from-browser chrome`.
Supported browsers include Chrome, Firefox, Opera, Edge, and Chromium.

The import reports cookies found in the browser, unexpired cookies kept from the local
`.env`, and missing cookies for custom domains in local `FEEDS` or supplied with `--url`.
It drops expired entries and labels cookies without an expiry. The report checks cookie
presence and expiry only. Public feeds need no login. For a missing subscriber-only site,
open the publication in the same browser profile, sign in there, and rerun the command.

Add `--print` to copy private JSON into **Settings → Substack access** or GitHub Actions
secrets. Keep that output out of chats, screenshots and logs.

## Use

```sh
uv run rss-to-kindle fetch              # Fetch and send new articles
uv run rss-to-kindle fetch --latest     # Only the latest article from each feed
uv run rss-to-kindle fetch --days 7     # Articles from the last seven days
uv run rss-to-kindle --help
```

Already sent article URLs are recorded in `~/.rss-to-kindle/sent.json` to avoid sending them
again. `uv run rss-to-kindle preview <url>` builds an EPUB locally without sending it; the
argument can also be a local PDF file.

### Character guides

`rss-to-kindle dictionary book.epub` builds a Kindle dictionary that describes a book's
characters as they are first introduced. It needs an OpenRouter API key and
[Kindling](https://github.com/open-greek/kindling). The AWS library can also build guides and
[sync them to a jailbroken Kindle](deploy/aws.md#character-guides).

### PDFs

A URL that serves a PDF (a paper, report, or slide deck) is converted to a reflowable EPUB
instead of being sent as fixed pages. The page is segmented into columns, so single-column,
two-column, and mixed layouts read in order. Paragraphs, headings, lists, quotations, italics,
sub- and superscripts, and footnotes are rebuilt from the text layer, including the OCR layer of
scanned documents. Figures, equations, tables, and code are cropped from the page as images so
they look as they do in the PDF. Page numbers, running headers, and sideways margin stamps are
dropped, headings become the Kindle table of contents, and the first page is the cover. Pages
without a usable text layer, such as scans without OCR, are included as page images.
Password-protected PDFs and documents over 400 pages are not converted.

## GitHub Actions

**Deploy AWS library** runs checks on pull requests to `main`. After a merge or direct push
to `main`, it runs those checks again and deploys the passing revision with CDK.
[Configure the AWS role and GitHub environment](deploy/aws.md#github-actions-deployment)
before enabling deployments in a fork.

**Fetch & Send Articles** is a separate, optional workflow. When enabled, it runs `fetch`
every six hours and can also be started manually. Leave it disabled if AWS polls the same
feeds to avoid duplicate deliveries. To use it, add these repository secrets under
**Settings → Secrets and variables → Actions**.

| Secret | Description |
|---|---|
| `SENDER_EMAIL`, `SENDER_PASSWORD` | Sender credentials |
| `SMTP_HOST`, `SMTP_PORT` | SMTP server and port |
| `KINDLE_EMAIL` | Kindle delivery address |
| `FEEDS` | Comma-separated RSS feed URLs |
| `SUBSTACK_SESSION_COOKIE`, `SUBSTACK_CONNECT_COOKIES` | Optional paid Substack cookies |

## Private one-off web service

The web form queues one URL at a time and records request status in SQLite. It needs
`KINDLE_EMAIL`, `SENDER_EMAIL`, and `SENDER_PASSWORD`, but does not require `FEEDS`. For local
development, bind Gunicorn to loopback and configure the owner login:

```sh
WEB_OWNER_LOGIN=you@example.com WEB_BASE_PATH="" \
  WEB_DB_PATH=/tmp/rss-to-kindle-jobs.sqlite3 \
  uv run gunicorn --workers 1 --bind 127.0.0.1:8000 'rss_to_kindle.web:create_app()'

# Health is generic and does not include credentials or article data
curl -fsS http://127.0.0.1:8000/api/health

# Job APIs require the identity header supplied by the trusted proxy
curl -fsS -H 'Tailscale-User-Login: you@example.com' \
  http://127.0.0.1:8000/api/jobs
```

The app trusts `Tailscale-User-Login` only when a trusted private proxy supplies it. Keep the
service behind that proxy; the header alone is not authentication. See the
[Docker deployment guide](deploy/README.md) for the self-hosted setup.
