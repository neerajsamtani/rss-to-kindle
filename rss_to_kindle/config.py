import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ENV_PATH = Path(".env")
ENV_EXAMPLE_PATH = Path(".env.example")
DICTIONARY_MODEL = "anthropic/claude-haiku-5.5"


def load_config(require_feeds: bool = True) -> dict:
    """Load configuration from .env and validate delivery settings.

    FEEDS remains required for the scheduled RSS workflow. One-off article actions
    pass ``require_feeds=False`` because they do not depend on a configured feed.
    """
    load_dotenv()

    session_cookie, session_expires = _parse_session_cookie()
    connect_cookies, connect_expires = _parse_connect_cookies()

    config = {
        "feeds": _parse_feeds(os.getenv("FEEDS", "")),
        "substack_session_cookie": session_cookie,
        "substack_session_cookie_expires": session_expires,
        "substack_connect_cookies": connect_cookies,
        "substack_connect_cookies_expires": connect_expires,
        "kindle_email": os.getenv("KINDLE_EMAIL", ""),
        "sender_email": os.getenv("SENDER_EMAIL", ""),
        "sender_password": os.getenv("SENDER_PASSWORD", ""),
        "smtp_host": os.getenv("SMTP_HOST", "smtp.gmail.com"),
        "smtp_port": int(os.getenv("SMTP_PORT", "587")),
    }

    _validate(config, require_feeds=require_feeds)
    return config


def load_delivery_config() -> dict:
    """Load validated Kindle delivery settings without requiring FEEDS."""
    return load_config(require_feeds=False)


def _parse_feeds(raw: str) -> list[str]:
    """Parse comma-separated feed URLs."""
    if not raw.strip():
        return []
    return [url.strip() for url in raw.split(",") if url.strip()]


def _parse_session_cookie() -> tuple[str, int | None]:
    """Parse SUBSTACK_SESSION_COOKIE JSON env var into (value, expires) tuple."""
    raw = os.getenv("SUBSTACK_SESSION_COOKIE", "")
    if not raw.strip():
        return "", None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return "", None
    if isinstance(data, dict) and "value" in data:
        return data["value"], data.get("expires")
    return "", None


def _parse_connect_cookies() -> tuple[dict[str, str], dict[str, int]]:
    """Parse SUBSTACK_CONNECT_COOKIES JSON env var.

    Returns (cookies, expires) where cookies maps domain to cookie value and
    expires maps domain to expiry timestamp.
    """
    raw = os.getenv("SUBSTACK_CONNECT_COOKIES", "")
    if not raw.strip():
        return {}, {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"Warning: Failed to parse SUBSTACK_CONNECT_COOKIES: {e}", file=sys.stderr)
        return {}, {}
    if not isinstance(data, dict):
        return {}, {}
    cookies = {}
    expires = {}
    for domain, entry in data.items():
        if not isinstance(domain, str) or not isinstance(entry, dict):
            continue
        if "value" in entry:
            cookies[domain] = entry["value"]
            if entry.get("expires") is not None:
                expires[domain] = entry["expires"]
    return cookies, expires


def load_substack_cookies() -> tuple[str, dict[str, str]]:
    """Load just the Substack cookie values without full validation."""
    load_dotenv()
    session_cookie, _ = _parse_session_cookie()
    connect_cookies, _ = _parse_connect_cookies()
    return session_cookie, connect_cookies


def _validate(config: dict, require_feeds: bool = True) -> None:
    """Validate required fields, optionally allowing a one-off URL with no FEEDS."""
    required = [
        ("kindle_email", "KINDLE_EMAIL"),
        ("sender_email", "SENDER_EMAIL"),
        ("sender_password", "SENDER_PASSWORD"),
    ]
    if require_feeds:
        required.insert(0, ("feeds", "FEEDS"))
    missing = [env_name for key, env_name in required if not config.get(key)]
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")


def load_feeds() -> list[str]:
    """Load just the feed URLs from .env without full config validation."""
    load_dotenv()
    return _parse_feeds(os.getenv("FEEDS", ""))


def load_dictionary_config() -> tuple[str, str]:
    """Load the OpenRouter key and model used to generate character dictionaries."""
    load_dotenv()
    key = os.getenv("OPENROUTER_API_KEY", "")
    if not key:
        raise ValueError("Missing required environment variables: OPENROUTER_API_KEY")
    return key, os.getenv("DICTIONARY_MODEL") or DICTIONARY_MODEL


def _update_existing_env_key(key: str, new_line: str) -> bool:
    """Update a key in an existing .env and report whether the file existed."""
    if not ENV_PATH.exists():
        return False
    lines = ENV_PATH.read_text().splitlines()
    for i, line in enumerate(lines):
        if line.startswith(f"{key}="):
            lines[i] = new_line
            break
    else:
        lines.append(new_line)
    ENV_PATH.write_text("\n".join(lines) + "\n")
    return True


def save_cookie_to_env(cookie_value: str, expires: int | None = None) -> None:
    """Write or update SUBSTACK_SESSION_COOKIE as JSON in the .env file."""
    key = "SUBSTACK_SESSION_COOKIE"
    data: dict = {"value": cookie_value} if cookie_value else {}
    if expires is not None:
        data["expires"] = expires
    new_line = f"{key}={json.dumps(data)}"

    if _update_existing_env_key(key, new_line):
        return
    if ENV_EXAMPLE_PATH.exists():
        lines = ENV_EXAMPLE_PATH.read_text().splitlines()
        for i, line in enumerate(lines):
            if line.startswith(f"{key}="):
                lines[i] = new_line
                break
        ENV_PATH.write_text("\n".join(lines) + "\n")
    else:
        ENV_PATH.write_text(new_line + "\n")


def save_connect_cookies_to_env(cookies: dict[str, dict]) -> None:
    """Write or update SUBSTACK_CONNECT_COOKIES as JSON in the .env file.

    Each entry is {domain: {"value": "...", "expires": ...}}.
    """
    key = "SUBSTACK_CONNECT_COOKIES"
    new_line = f"{key}={json.dumps(cookies)}"

    if not _update_existing_env_key(key, new_line):
        ENV_PATH.write_text(new_line + "\n")
