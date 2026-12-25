import json
import os
from datetime import UTC, datetime
from pathlib import Path

import click
from dotenv import dotenv_values

from .config import (
    ENV_PATH,
    load_config,
    load_dictionary_config,
    load_feeds,
    load_substack_cookies,
    save_connect_cookies_to_env,
    save_cookie_to_env,
)
from .dictionary import pipeline
from .dictionary.characters import openrouter
from .dictionary.epub import read_book
from .extractor import extract_article
from .feed import fetch_feed, filter_recent
from .fetcher import fetch_article_html
from .kindle import build_epub, send_expiry_notification, send_to_kindle
from .state import STATE_DIR, is_sent, mark_sent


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


def _saved_cookie_data() -> tuple[dict, dict]:
    """Read only the local file we update, never export unrelated shell secrets."""
    saved = dotenv_values(ENV_PATH, interpolate=False)
    entries = []
    for key in ("SUBSTACK_SESSION_COOKIE", "SUBSTACK_CONNECT_COOKIES"):
        try:
            data = json.loads(saved.get(key) or "{}")
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            raise click.ClickException(f"Invalid JSON in {key}. Fix .env and retry.")
        entries.append(data)
    return entries[0], entries[1]


def _usable_cookie(entry: dict, now: float) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("value"), str) or not entry["value"]:
        return False
    expiry = entry.get("expires")
    return expiry is None or (type(expiry) is int and now < expiry <= 253402300799)


def _echo_cookie_secrets(session: dict, publications: dict) -> None:
    click.echo(
        "\nPrivate JSON for Settings → Substack access or GitHub Actions secrets. "
        "Keep these values private.",
        err=True,
    )
    if session:
        click.echo(f"\nSUBSTACK_SESSION_COOKIE\n{json.dumps(session)}")
    if publications:
        click.echo(f"\nSUBSTACK_CONNECT_COOKIES\n{json.dumps(publications)}")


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
            f"Could not read cookies from {browser}.\n"
            "Make sure the browser is closed and try again."
        ) from e

    now = datetime.now(UTC).timestamp()
    saved_session, saved_publications = _saved_cookie_data()
    saved = {host: entry for host, entry in saved_publications.items() if host != "substack.com"}
    if saved_session:
        saved["substack.com"] = saved_session
    retained = {host: entry for host, entry in saved.items() if _usable_cookie(entry, now)}
    removed = saved.keys() - retained.keys()
    custom_domains = {
        host
        for host in feed_domains
        if host != "substack.com" and not host.endswith(".substack.com")
    }
    imported = {}
    for cookie in jar:
        host = cookie.domain.lstrip(".").lower()
        if not (
            (cookie.name == "substack.sid" and host == "substack.com")
            or (cookie.name == "connect.sid" and host in custom_domains)
        ):
            continue
        entry = {"value": cookie.value}
        if cookie.expires is not None:
            entry["expires"] = cookie.expires
        if _usable_cookie(entry, now):
            imported[host] = entry

    merged = retained | imported
    publications = merged.copy()
    session = publications.pop("substack.com", {})
    if session != saved_session:
        save_cookie_to_env(session.get("value", ""), session.get("expires"))
    # A first session import can copy placeholder publication cookies from .env.example.
    if publications != saved_publications or (session and not saved_session):
        save_connect_cookies_to_env(publications)

    click.echo(f"Substack cookies from {browser} and .env (UTC)")
    for domain in sorted(removed):
        click.echo(f"  Removed expired or invalid saved cookie — {domain}")
    missing = []
    for domain in ["substack.com", *sorted(custom_domains | publications.keys())]:
        if domain in merged:
            source = f"Imported from {browser}" if domain in imported else "Kept from .env"
            click.echo(f"  {domain} — {source} · {_format_expiry(merged[domain].get('expires'))}")
        else:
            missing.append(domain)
            click.echo(f"  {domain} — No cookie found")
    click.echo(
        f"{len(imported)} imported · {len(retained.keys() - imported.keys())} kept · "
        f"{len(missing)} missing"
    )
    if missing:
        click.echo(
            "For subscriber-only posts, open each missing site in the same browser profile, "
            "sign in there and rerun this command. Public feeds need no cookie."
        )
    if not imported:
        raise click.ClickException(f"No current Substack cookies found in {browser}.")
    _warn_cookie_expiry(session.get("expires"), publications)
    if print_secrets:
        _echo_cookie_secrets(session, publications)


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
    help="Print private JSON for Substack access settings or GitHub Actions secrets.",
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
    is_local_pdf = local_pdf.suffix.lower() == ".pdf" and local_pdf.is_file()
    click.echo(f"{'Converting' if is_local_pdf else 'Fetching'}: {url}")
    try:
        if is_local_pdf:
            from .pdf import extract_pdf_article

            article = extract_pdf_article(local_pdf.read_bytes(), local_pdf.name)
        else:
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

    epub_data = build_epub(article)

    if output is None:
        safe_title = article.title.replace(":", " -")
        safe_title = "".join(c if c not in '/\\<>"|?*' else "_" for c in safe_title)
        output = f"{safe_title[:80]}.epub"

    Path(output).write_bytes(epub_data)
    click.echo(f"Saved: {output}")


@main.command()
@click.argument("epub", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--output", "-o", type=click.Path(path_type=Path), help="Where to write the .mobi.")
def dictionary(epub, output):
    """Build a spoiler-safe Kindle character dictionary from an EPUB."""
    data = epub.read_bytes()
    cost = 0.0

    def add(amount: float) -> None:
        nonlocal cost
        cost += amount

    try:
        key, model = load_dictionary_config()
        compiler = pipeline.find_compiler()
        book = read_book(data)
        identifier = pipeline.book_id(data)
        cache = STATE_DIR / "dictionaries" / f"{identifier[:16]}.json"
        cache.parent.mkdir(parents=True, exist_ok=True)

        def save(text: str) -> None:
            partial = cache.with_suffix(".tmp")
            partial.write_text(text, "utf-8")
            partial.replace(cache)

        characters = pipeline.extract(
            book,
            model,
            openrouter(key, model, add),
            cache.read_text("utf-8") if cache.exists() else None,
            save,
            lambda done, total: click.echo(f"Reading section {done + 1} of {total}"),
        )
        output = output or Path(pipeline.filename(book.title, identifier))
        pipeline.compile_dictionary(
            characters, book.title, identifier, book.language, output, compiler
        )
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Wrote {output} with {len(characters)} characters (model cost ${cost:.4f}).")
