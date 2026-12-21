"""Self-hosted web app with a simulated pipeline, for browser testing without Tailscale or SMTP.

Each request gets the Tailscale-User-Login header the trusted proxy would add, so any browser
can drive the logged-in pages. URLs containing "fail" fail. Never deploy this file.

    uv run python -m dev.web_server --port 8766
"""

import argparse
import ipaddress
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from rss_to_kindle.web import create_app

OWNER = "owner@example.test"


def simulated_processor(url, _config, on_stage, delay=1.0):
    for stage in ("fetching", "extracting", "sending"):
        time.sleep(delay)
        on_stage(stage)
    if "fail" in url:
        raise RuntimeError("Simulated failure: the URL contains 'fail'.")
    return SimpleNamespace(title="Simulated: " + url.rsplit("/", 1)[-1])


def with_login(app, login: str):
    def middleware(environ, start_response):
        if login:
            environ["HTTP_TAILSCALE_USER_LOGIN"] = login
        return app(environ, start_response)

    return middleware


def build(database: Path, login: str = OWNER, delay: float = 1.0):
    app = create_app(
        delivery_config={},
        processor=lambda url, config, on_stage: simulated_processor(url, config, on_stage, delay),
        database_path=database,
        owner_login=OWNER,
        base_path="",
    )
    app.wsgi_app = with_login(app.wsgi_app, login)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument(
        "--login",
        default=OWNER,
        help=f"Login sent as Tailscale-User-Login. The owner is {OWNER}; "
        "use another address to see the 403 page, or '' to send none.",
    )
    parser.add_argument("--worker-delay", type=float, default=1.0)
    args = parser.parse_args()
    if not ipaddress.ip_address(args.host).is_loopback:
        parser.error("The dev server only binds to a loopback address.")
    with tempfile.TemporaryDirectory() as temp:
        app = build(Path(temp) / "jobs.sqlite3", args.login, args.worker_delay)
        print(f"Web dev server: http://{args.host}:{args.port}/")
        app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
