import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import click
from dotenv import load_dotenv

from .config import (
    ENV_PATH,
    add_feed_to_env,
    load_config,
    load_feeds,
    load_substack_cookies,
    remove_feed_from_env,
    save_connect_cookies_to_env,
    save_cookie_to_env,
    save_kindle_email_to_env,
)
from .extractor import extract_article
from .feed import fetch_feed, filter_recent
from .fetcher import fetch_article_html
from .kindle import build_epub, send_expiry_notification, send_to_kindle
from .state import STATE_DIR, get_history, is_sent, mark_sent


def _process_feeds(config: dict, latest_only: bool = False, days: int = 3) -> int:
    """Check all feeds, fetch new articles, and send to Kindle. Returns count of articles sent."""
    warnings = _warn_cookie_expiry(
        config.get("substack_session_cookie_expires"),
        _load_connect_cookies_raw(),
    )
    _email_cookie_expiry(
        warnings,
        config["sender_email"],
        config["sender_password"],
        config["smtp_host"],
        config["smtp_port"],
    )
    sent_count = 0

    for feed_url in config["feeds"]:
        click.echo(f"Checking feed: {feed_url}")
        try:
            articles = fetch_feed(feed_url)
        except Exception as e:
            click.echo(f"  Error parsing feed: {e}", err=True)
            continue

        articles = filter_recent(articles, days)

        if latest_only:
            articles = articles[:1]

        for feed_article in articles:
            if not feed_article.url:
                continue
            if is_sent(feed_article.url):
                click.echo(f"  Skipping (already sent): {feed_article.title}")
                continue

            click.echo(f"  Fetching: {feed_article.title}")
            try:
                raw_html = fetch_article_html(
                    feed_article.url,
                    config["substack_session_cookie"],
                    is_substack=feed_article.is_substack,
                    connect_cookies=config["substack_connect_cookies"],
                )
            except Exception as e:
                click.echo(f"    Error fetching article: {e}", err=True)
                continue

            if feed_article.is_substack:
                has_cookie = bool(
                    config["substack_session_cookie"] or config["substack_connect_cookies"]
                )
                _check_substack_paywall(raw_html, has_cookie)

            article = extract_article(
                raw_html,
                author=feed_article.author,
                published=feed_article.published,
                is_substack=feed_article.is_substack,
                url=feed_article.url,
            )

            click.echo("    Sending to Kindle...")
            try:
                send_to_kindle(
                    article=article,
                    kindle_email=config["kindle_email"],
                    sender_email=config["sender_email"],
                    sender_password=config["sender_password"],
                    smtp_host=config["smtp_host"],
                    smtp_port=config["smtp_port"],
                )
            except Exception as e:
                click.echo(f"    Error sending email: {e}", err=True)
                continue

            mark_sent(
                feed_article.url,
                title=feed_article.title,
                author=feed_article.author,
                feed_url=feed_url,
            )
            sent_count += 1
            click.echo(f"    Sent: {feed_article.title}")

    return sent_count


@click.group()
def main():
    """Monitor RSS feeds and send articles to Kindle."""
    pass


SUPPORTED_BROWSERS = ["chrome", "firefox", "opera", "edge", "chromium"]

COOKIE_EXPIRY_WARNING_DAYS = 14


def _format_expiry(expires: int | None) -> str:
    """Format a cookie expiry timestamp as a human-readable string."""
    if expires is None:
        return "unknown expiry"
    expiry = datetime.fromtimestamp(expires, tz=UTC)
    days_left = (expiry.date() - datetime.now(UTC).date()).days
    date_str = expiry.strftime("%b %d, %Y")
    if days_left < 0:
        return f"expired on {date_str}"
    return f"expires {date_str} ({days_left} day{'s' if days_left != 1 else ''} left)"


def _load_connect_cookies_raw() -> dict[str, dict]:
    """Load the raw SUBSTACK_CONNECT_COOKIES JSON (with expiry metadata intact)."""
    raw = os.getenv("SUBSTACK_CONNECT_COOKIES", "")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if isinstance(data, dict):
        return {k: v for k, v in data.items() if isinstance(v, dict)}
    return {}


def _warn_cookie_expiry(
    session_expires: int | None = None,
    connect_cookies: dict[str, dict] | None = None,
) -> list[str]:
    """Warn the user if any Substack cookies are expired or expiring soon."""
    today = datetime.now(UTC).date()
    warnings: list[str] = []

    if session_expires is not None:
        days_left = (datetime.fromtimestamp(session_expires, tz=UTC).date() - today).days
        if days_left < 0:
            warnings.append("substack.sid cookie has expired.")
        elif days_left < COOKIE_EXPIRY_WARNING_DAYS:
            warnings.append(f"substack.sid cookie expires in {days_left} day(s).")

    for domain, entry in (connect_cookies or {}).items():
        expires = entry.get("expires") if isinstance(entry, dict) else None
        if expires is None:
            continue
        days_left = (datetime.fromtimestamp(expires, tz=UTC).date() - today).days
        if days_left < 0:
            warnings.append(f"connect.sid cookie for {domain} has expired.")
        elif days_left < COOKIE_EXPIRY_WARNING_DAYS:
            warnings.append(f"connect.sid cookie for {domain} expires in {days_left} day(s).")

    for warning in warnings:
        click.echo(
            f"Warning: {warning}\n  Run: rss-to-kindle substack-login --from-browser <browser>",
            err=True,
        )
    return warnings


def _email_cookie_expiry(
    warnings: list[str],
    sender_email: str,
    sender_password: str,
    smtp_host: str,
    smtp_port: int,
) -> None:
    """Email the user if cookies are expired or expiring soon (rate-limited to once per 24h)."""
    if not warnings:
        return

    # Rate-limit to once per 24 hours to avoid inbox spam during poll mode
    notification_file = STATE_DIR / "auth_expiry_notification.json"
    try:
        data = json.loads(notification_file.read_text())
        last_sent = datetime.fromisoformat(data["sent_at"])
        if (datetime.now(UTC) - last_sent).total_seconds() < 86400:
            return
    except (FileNotFoundError, json.JSONDecodeError, KeyError, ValueError):
        pass

    try:
        send_expiry_notification(warnings, sender_email, sender_password, smtp_host, smtp_port)
        notification_file.parent.mkdir(parents=True, exist_ok=True)
        notification_file.write_text(json.dumps({"sent_at": datetime.now(UTC).isoformat()}))
    except Exception as e:
        click.echo(f"Warning: Failed to send expiry notification email: {e}", err=True)


def _echo_cookie_secrets() -> None:
    """Print the saved cookie values for pasting into GitHub Actions secrets.

    Read back from .env rather than re-serializing so the printed value is always
    byte-identical to what the workflow will read.
    """
    lines = ENV_PATH.read_text().splitlines() if ENV_PATH.exists() else []
    click.echo("\nPaste these into Settings → Secrets and variables → Actions:")
    for key in ("SUBSTACK_SESSION_COOKIE", "SUBSTACK_CONNECT_COOKIES"):
        for line in lines:
            if line.startswith(f"{key}="):
                click.echo(f"\n{key}")
                click.echo(line.split("=", 1)[1])


def _import_substack_cookie(
    browser: str,
    print_secrets: bool = False,
    target_url: str | None = None,
) -> None:
    """Import Substack session cookies from the given browser and save them to .env.

    Substack uses two session cookies: substack.sid on .substack.com and connect.sid
    on each newsletter's custom domain. We collect connect.sid per domain.
    """
    from urllib.parse import urlparse

    import browser_cookie3

    loader = getattr(browser_cookie3, browser)

    # Collect feed domains so we can filter connect.sid cookies to relevant ones
    feed_domains: set[str] = set()
    for feed_url in load_feeds():
        host = urlparse(feed_url).hostname
        if host:
            feed_domains.add(host)
    if target_url:
        parsed_url = urlparse(target_url)
        if (
            parsed_url.scheme not in {"http", "https"}
            or not parsed_url.hostname
            or parsed_url.username
            or parsed_url.password
        ):
            raise click.ClickException("--url must be a valid HTTP or HTTPS URL.")
        feed_domains.add(parsed_url.hostname)

    # Single loader call to avoid repeated keychain/password prompts on macOS
    try:
        click.echo(
            "Make sure you're logged into substack.com in your browser."
            "\nNote: you may see a pop-up asking you to authenticate"
            " so we can read your login state.",
            err=True,
        )
        jar = loader()
    except Exception as e:
        raise click.ClickException(
            f"Could not read cookies from {browser}: {e}\n"
            "Make sure the browser is closed and try again."
        ) from e

    session_cookie = ""
    session_expires: int | None = None
    connect_cookies: dict[str, dict] = {}
    for cookie in jar:
        if cookie.name == "substack.sid" and "substack.com" in cookie.domain:
            session_cookie = cookie.value
            session_expires = cookie.expires
        elif cookie.name == "connect.sid":
            cookie_domain = cookie.domain.lstrip(".")
            if cookie_domain in feed_domains:
                entry: dict = {"value": cookie.value}
                if cookie.expires is not None:
                    entry["expires"] = cookie.expires
                connect_cookies[cookie_domain] = entry

    if not session_cookie and not connect_cookies:
        raise click.ClickException(
            f"No Substack session cookie found in {browser}.\n"
            "Log into substack.com in that browser first, then re-run this command."
        )

    if session_cookie:
        save_cookie_to_env(session_cookie, session_expires)
    if connect_cookies:
        # Merge with any existing connect cookies (raw JSON format)
        existing_raw = _load_connect_cookies_raw()
        existing_raw.update(connect_cookies)
        save_connect_cookies_to_env(existing_raw)

    click.echo(f"Found Substack login from {browser}:")
    if session_cookie:
        click.echo(f"  substack.com — {_format_expiry(session_expires)}")
    for domain, entry in connect_cookies.items():
        click.echo(f"  {domain} — {_format_expiry(entry.get('expires'))}")
    _warn_cookie_expiry(session_expires, connect_cookies)
    if print_secrets:
        _echo_cookie_secrets()


def _check_substack_paywall(raw_html: str, has_cookie: bool) -> None:
    """Warn the user if a Substack paywall is detected."""
    if 'class="paywall"' not in raw_html:
        return
    if has_cookie:
        click.echo(
            "    Warning: Paywall detected — your Substack session cookie may be expired.\n"
            "    Run: rss-to-kindle substack-login --from-browser <browser>",
            err=True,
        )
    else:
        click.echo(
            "    Warning: Paywall detected — no Substack session cookies configured.\n"
            "    Run: rss-to-kindle substack-login --from-browser <browser>",
            err=True,
        )


@main.command("substack-login")
@click.option(
    "--from-browser",
    required=True,
    type=click.Choice(SUPPORTED_BROWSERS),
    help="Browser to read the Substack session cookie from.",
)
@click.option(
    "--print",
    "print_secrets",
    is_flag=True,
    help="Also print the cookie values for pasting into GitHub Actions secrets.",
)
@click.option(
    "--url",
    "target_url",
    help="Import the connect.sid cookie for this custom-domain URL, even without a feed.",
)
def substack_login(from_browser, print_secrets, target_url):
    """Import your Substack session cookie from a browser."""
    _import_substack_cookie(from_browser, print_secrets, target_url)


@main.command()
@click.option("--latest", is_flag=True, help="Only fetch the latest article from each feed.")
@click.option(
    "--days", default=3, type=int, help="Only process articles published within this many days."
)
def fetch(latest, days):
    """One-shot: check feeds, fetch & send any new articles."""
    config = load_config()
    sent = _process_feeds(config, latest_only=latest, days=days)
    click.echo(f"Done. Sent {sent} article(s).")


@main.command()
def poll():
    """Continuous: run fetch every POLL_INTERVAL_MINUTES."""
    config = load_config()
    interval = config["poll_interval_minutes"]
    click.echo(f"Polling every {interval} minutes. Press Ctrl+C to stop.")

    while True:
        sent = _process_feeds(config)
        click.echo(f"Cycle complete. Sent {sent} article(s). Sleeping {interval} minutes...")
        try:
            time.sleep(interval * 60)
        except KeyboardInterrupt:
            click.echo("\nStopped.")
            break


@main.command()
@click.option("--limit", default=20, type=int, help="Maximum number of articles to show.")
def history(limit):
    """Show recently sent articles."""
    records = get_history()
    if not records:
        click.echo("No articles sent yet.")
        return

    total = len(records)
    shown = records[:limit]

    for record in shown:
        title = record.title or record.url
        click.echo(f"  {title}")

        parts = []
        if record.author:
            parts.append(f"by {record.author}")
        if record.sent_at:
            parts.append(f"sent {record.sent_at[:10]}")
        if record.feed_url:
            parts.append(record.feed_url)
        if parts:
            click.echo(f"    {' | '.join(parts)}")

    if total > limit:
        click.echo(f"\nShowing {limit} of {total}")


@main.command("list")
def list_feeds():
    """Show configured feed URLs."""
    feeds = load_feeds()
    if not feeds:
        click.echo("No feeds configured. Add one with: rss-to-kindle add <url>")
        return

    for i, url in enumerate(feeds, 1):
        click.echo(f"  {i}. {url}")


@main.command()
@click.argument("url")
def add(url):
    """Add a feed URL to your configuration."""
    feeds = load_feeds()
    if url in feeds:
        click.echo(f"Feed already configured: {url}")
        return

    add_feed_to_env(url)
    load_dotenv(override=True)  # refresh so _import_substack_cookie sees the new feed
    click.echo(f"Added: {url}")

    # Detect Substack feeds and offer to import cookies for paid newsletters
    try:
        articles = fetch_feed(url)
    except Exception:
        return

    if not articles or not articles[0].is_substack:
        return

    from urllib.parse import urlparse

    hostname = urlparse(url).hostname
    _, connect_cookies = load_substack_cookies()
    if hostname and hostname in connect_cookies:
        return

    if not click.confirm(
        "This is a Substack newsletter. Is it a paid subscription?", default=False
    ):
        return

    click.echo(
        "Make sure you're logged into substack.com in your browser."
        "\nNote: you may see a pop-up asking you to authenticate"
        " so we can read your login state."
    )
    browser = click.prompt("Which browser?", type=click.Choice(SUPPORTED_BROWSERS))
    _import_substack_cookie(browser)


@main.command()
def init():
    """Interactive first-run setup — Kindle email, Substack login, and feed configuration."""
    load_dotenv()
    sender = os.getenv("SENDER_EMAIL", "")
    if not sender:
        raise click.ClickException(
            "SENDER_EMAIL is not set. Add it to your .env file before running init."
        )

    # Step 1: Kindle email
    click.echo(
        "To find your Send to Kindle email address, go to:"
        "\nhttps://www.amazon.com/hz/mycd/digital-console/contentlist/pdocs/dateDsc"
        "\n  → Preferences → Personal Document Settings"
    )
    email = click.prompt("\nKindle email address")
    save_kindle_email_to_env(email)
    click.echo(f"Saved KINDLE_EMAIL={email} to .env")

    click.echo(
        f'\nWhile you\'re there, add "{sender}" to the Approved Personal Document E-mail List.'
    )
    click.confirm("Done?", default=True)

    # Step 2: Add feeds
    click.echo("\nAdd feed URLs (leave blank to finish):")
    while True:
        url = click.prompt("Feed URL", default="", show_default=False)
        if not url:
            break
        add_feed_to_env(url)
        click.echo(f"  Added: {url}")

    # Step 3: Substack login
    if click.confirm("\nDo you have any paid Substack subscriptions?"):
        click.echo(
            "Make sure you're logged into substack.com in your browser."
            "\nNote: you may see a pop-up asking you to authenticate"
            " so we can read your login state."
        )
        browser = click.prompt(
            "Which browser?",
            type=click.Choice(SUPPORTED_BROWSERS),
        )
        _import_substack_cookie(browser)

    click.echo("\nSetup complete! Run 'rss-to-kindle fetch' to send articles to your Kindle.")


@main.command()
@click.argument("url")
def remove(url):
    """Remove a feed URL from your configuration."""
    try:
        remove_feed_from_env(url)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    click.echo(f"Removed: {url}")


@main.command()
@click.argument("url")
@click.option("--output", "-o", type=click.Path(), default=None, help="Output path for the EPUB.")
def preview(url, output):
    """Generate an EPUB locally without sending to Kindle.

    URL may also be the path of a local PDF file.
    """
    session_cookie, connect_cookies = load_substack_cookies()

    from .extractor import EmptyArticleError, LoginRequiredError, SubscriptionRequiredError
    from .fetcher import HTTPStatusError, PublicFetchError, UnsafeURL
    from .pipeline import PipelineError, extract_url_article

    local_pdf = Path(url)
    if local_pdf.suffix.lower() == ".pdf" and local_pdf.is_file():
        from .pdf import extract_pdf_article

        click.echo(f"Converting: {local_pdf}")
        try:
            article = extract_pdf_article(local_pdf.read_bytes(), local_pdf.name)
        except EmptyArticleError as e:
            raise click.ClickException(str(e)) from e
        _write_preview(article, output)
        return

    click.echo(f"Fetching: {url}")
    try:
        article = extract_url_article(
            url,
            {
                "substack_session_cookie": session_cookie,
                "substack_connect_cookies": connect_cookies,
            },
        )
    except PipelineError as e:
        raise click.ClickException(e.user_message) from e
    except (
        EmptyArticleError,
        HTTPStatusError,
        LoginRequiredError,
        PublicFetchError,
        SubscriptionRequiredError,
        UnsafeURL,
    ) as e:
        raise click.ClickException(str(e)) from e
    except Exception as e:
        raise click.ClickException("The page could not be prepared as a readable article.") from e

    _write_preview(article, output)


def _write_preview(article, output: str | None) -> None:
    epub_data = build_epub(article)

    if output is None:
        safe_title = article.title.replace(":", " -")
        safe_title = "".join(c if c not in '/\\<>"|?*' else "_" for c in safe_title)
        output = f"{safe_title[:80]}.epub"

    Path(output).write_bytes(epub_data)
    click.echo(f"Saved: {output}")
