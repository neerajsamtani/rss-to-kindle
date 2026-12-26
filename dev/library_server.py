"""Local stand-in for the AWS library, for browser testing without Google or AWS.

It serves infra/site, replaces Cognito with a persona picker that still runs the client's
authorization code and PKCE exchange, and calls the real API handler against moto. A simulated
worker moves submitted jobs to "ready" without network access. Never deploy this file.

    uv run --group aws python -m dev.library_server --port 8765
"""

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "infra" / "site"
SHARED_STATIC = ROOT / "rss_to_kindle" / "web_static"
CLIENT_ID = "dev-client"

# Keep moto and the API handler away from real credentials before boto3 is imported.
for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_REGION"):
    os.environ.pop(name, None)
os.environ.update(
    AWS_DEFAULT_REGION="us-east-1",
    AWS_ACCESS_KEY_ID="testing",
    AWS_SECRET_ACCESS_KEY="testing",
    JOBS="jobs",
    FEEDS_TABLE="feeds",
    GUIDES="guides",
    BUCKET="books-dev",
    CONFIG="/rss-to-kindle/config",
    ACCESS="invited",
    POLLER="dev-poller",
)

import boto3  # noqa: E402
from flask import (  # noqa: E402
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    request,
    send_from_directory,
)
from moto import mock_aws  # noqa: E402

from rss_to_kindle.cloud import api, devices, guide_worker, guides, store  # noqa: E402


class Persona:
    def __init__(self, key, sub, email, label, *, invited=True, admin=False, member=True):
        self.key, self.sub, self.email, self.label = key, sub, email, label
        self.invited, self.admin, self.member = invited, admin, member


PERSONAS = {
    p.key: p
    for p in (
        Persona("owner", "dev-owner", "owner@example.test", "Owner (admin)", admin=True),
        Persona("reader", "dev-reader", "reader@example.test", "Invited reader"),
        Persona(
            "revoked",
            "dev-revoked",
            "revoked@example.test",
            "Revoked reader: signs in, then the API refuses access",
            invited=False,
        ),
        Persona(
            "stranger",
            "dev-stranger",
            "stranger@example.test",
            "Uninvited account: Cognito rejects the sign-in",
            invited=False,
            member=False,
        ),
    )
}

lock = threading.RLock()
codes: dict[str, dict] = {}
tokens: dict[str, str] = {}
refresh_tokens: dict[str, str] = {}
_mock = None
_real_client = boto3.client


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _iso(minutes_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()


def _create_tables():
    ddb = boto3.client("dynamodb")
    ddb.create_table(
        TableName="jobs",
        KeySchema=[dict(AttributeName="id", KeyType="HASH")],
        AttributeDefinitions=[
            dict(AttributeName=k, AttributeType="S")
            for k in ("id", "history", "created", "pending")
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            dict(
                IndexName="history",
                KeySchema=[
                    dict(AttributeName="history", KeyType="HASH"),
                    dict(AttributeName="created", KeyType="RANGE"),
                ],
                Projection=dict(ProjectionType="ALL"),
            ),
            dict(
                IndexName="pending",
                KeySchema=[dict(AttributeName="pending", KeyType="HASH")],
                Projection=dict(ProjectionType="KEYS_ONLY"),
            ),
        ],
    )
    ddb.create_table(
        TableName="feeds",
        KeySchema=[dict(AttributeName="id", KeyType="HASH")],
        AttributeDefinitions=[dict(AttributeName=k, AttributeType="S") for k in ("id", "owner")],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            dict(
                IndexName="byOwner",
                KeySchema=[dict(AttributeName="owner", KeyType="HASH")],
                Projection=dict(ProjectionType="ALL"),
            )
        ],
    )
    ddb.create_table(
        TableName="guides",
        KeySchema=[dict(AttributeName="id", KeyType="HASH")],
        AttributeDefinitions=[
            dict(AttributeName=k, AttributeType="S") for k in ("id", "owner", "created")
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            dict(
                IndexName="byOwner",
                KeySchema=[
                    dict(AttributeName="owner", KeyType="HASH"),
                    dict(AttributeName="created", KeyType="RANGE"),
                ],
                Projection=dict(ProjectionType="ALL"),
            )
        ],
    )
    sqs = boto3.client("sqs")
    os.environ["GUIDE_QUEUE"] = sqs.create_queue(QueueName="dev-guides")["QueueUrl"]
    os.environ["QUEUE"] = boto3.client("sqs").create_queue(QueueName="dev")["QueueUrl"]
    store.books().create_bucket(Bucket=os.environ["BUCKET"])


def _book(user: str, job_id: str, title: str) -> str:
    key = f"books/{user}/{job_id}.epub"
    store.books().put_object(
        Bucket=os.environ["BUCKET"],
        Key=key,
        Body=f"Simulated EPUB for {title}\n".encode(),
        ContentType="application/epub+zip",
    )
    return key


def _seed_job(user: str, index: int, status: str, minutes_ago: int, **fields) -> None:
    job_id = store.digest(f"seed:{user}:{index}")
    title = fields.pop("title", f"Sample article {index}")
    item = {
        "id": job_id,
        "history": user,
        "created": _iso(minutes_ago),
        "updated": _iso(minutes_ago),
        "status": status,
        "source": "manual",
        "mode": "preview",
        "title": title,
        "url": f"https://example.test/articles/{index}",
        **fields,
    }
    if status in ("ready", "sent"):
        item.update(book=_book(user, job_id, title), expires=int(time.time()) + 30 * 86400)
    store.jobs().put_item(Item=item)


def _seed_guides(owner: str) -> None:
    device = store.digest("seed:device")
    ready = store.digest("seed:guide:1")
    for index, fields in enumerate(
        (
            dict(
                id=ready,
                title="The Glass Harbour",
                status="ready",
                filename="character-guide-the-glass-harbour-00000000.mobi",
                sha256=hashlib.sha256(b"Simulated guide").hexdigest(),
            ),
            dict(
                id=store.digest("seed:guide:2"),
                title="A Winter Almanac",
                status="failed",
                error="OpenRouter refused the request (402).",
            ),
        )
    ):
        guide = dict(
            kind="guide", owner=owner, created=_iso(60 + index), updated=_iso(60 + index), **fields
        )
        guides.table().put_item(Item=guide)
        if guide["status"] == "ready":
            store.books().put_object(
                Bucket=os.environ["BUCKET"],
                Key=guides.file_key(guide, "guide.mobi"),
                Body=b"Simulated guide",
            )
    guides.table().put_item(
        Item=dict(
            id=device,
            kind="device",
            owner=owner,
            name="Bedside Paperwhite",
            created=_iso(600),
            seen=_iso(12),
            installed=[ready],
        )
    )


def seed() -> None:
    _create_tables()
    table = store.jobs()
    table.put_item(
        Item={
            "id": "invitations",
            "emails": {p.email for p in PERSONAS.values() if p.invited and not p.admin},
        }
    )
    for persona in PERSONAS.values():
        if persona.member:
            table.put_item(
                Item={"id": "member#" + persona.sub, "email": persona.email, "admin": persona.admin}
            )

    owner = PERSONAS["owner"].sub
    table.put_item(
        Item={
            "id": "settings#" + owner,
            "kindle_email": "owner@kindle.com",
            "delivery": "preview",
            "smtp_host": "smtp.gmail.com",
            "scheduled": False,
            "revision": 1,
            "openrouter_saved": True,
        }
    )
    _seed_guides(owner)
    _seed_job(owner, 0, "ready", 5, title="A long read about quiet libraries")
    _seed_job(
        owner,
        1,
        "failed",
        10,
        error="Article returned HTTP 404.",
        title="",
    )
    _seed_job(owner, 2, "uncertain", 15, error=store.UNCERTAIN)
    _seed_job(owner, 3, "interrupted", 20, error="The worker stopped. Submit the link again.")
    _seed_job(owner, 4, "sent", 25, source="rss")
    # More than one page (30) of history, so "Load older requests" can be exercised.
    for index in range(5, 36):
        _seed_job(owner, index, "ready", 30 + index)
    for url, enabled, checked in (
        ("https://example.test/feed.xml", True, _iso(90)),
        ("https://paused.example.test/rss", False, None),
    ):
        item = {"id": store.digest(owner + ":" + url), "owner": owner, "url": url}
        item["enabled"] = enabled
        if checked:
            item["checked"] = checked
        store.feeds().put_item(Item=item)

    reader = PERSONAS["reader"].sub
    _seed_job(reader, 0, "ready", 3, title="Reader's first book")
    _seed_job(reader, 1, "failed", 8, error="Could not extract readable content.")


def reset() -> None:
    global _mock
    with lock:
        if _mock:
            _mock.stop()
        _mock = mock_aws()
        _mock.start()
        codes.clear()
        tokens.clear()
        refresh_tokens.clear()
        seed()


class _FakeLambda:
    """Stands in for the poller Lambda behind "Check now"."""

    def invoke(self, FunctionName, InvocationType, Payload):  # noqa: N803
        event = json.loads(Payload)
        feed = store.feeds().get_item(Key={"id": event["feed_id"]}).get("Item")
        if not feed or feed.get("owner") != event.get("owner"):
            return {"StatusCode": 202}
        article = f"https://example.test/from-feed/{secrets.token_hex(4)}"
        store.enqueue(feed["owner"], "rss", article, url=article, feed=feed["id"])
        store.feeds().update_item(
            Key={"id": feed["id"]},
            UpdateExpression="SET checked=:now, #e=:none",
            ExpressionAttributeNames={"#e": "error"},
            ExpressionAttributeValues={":now": store.now(), ":none": ""},
        )
        return {"StatusCode": 202}


def _client(service, *args, **kwargs):
    return _FakeLambda() if service == "lambda" else _real_client(service, *args, **kwargs)


boto3.client = _client


def _advance(job_id: str, delay: float) -> None:
    with lock:
        job = store.claim(job_id)
    if not job:
        return
    time.sleep(delay)
    with lock:
        if "fail" in job.get("url", ""):
            store.update(job, "failed", error="Simulated failure: the URL contains 'fail'.")
            return
        title = job.get("url") or "Uploaded PDF"
        if job["source"] == "resend":
            original = store.get(job["original"]) or {}
            title, book = original.get("title", title), original.get("book")
        else:
            title = job.get("title") or "Simulated: " + title.rsplit("/", 1)[-1]
            book = _book(job["history"], job_id, title)
        store.update(job, "building", title=title, book=book, expires=int(time.time()) + 30 * 86400)
    time.sleep(delay)
    with lock:
        store.update(job, "ready")


def _build_guide(guide_id: str, delay: float) -> None:
    """Move a guide through the real states without a language model or compiler."""
    for status, done in (("reading", 1), ("reading", 2), ("building", 3)):
        time.sleep(delay)
        with lock:
            guide = guides.table().get_item(Key={"id": guide_id}).get("Item")
            if not guide:
                return
            title = guide["title"] or "Uploaded book"
            guides.change(guide, status=status, title=title, done=done, total=3)
    time.sleep(delay)
    with lock:
        body = f"Simulated guide {title}".encode()
        guide_worker.write(guide, "guide.mobi", body, "application/x-mobipocket-ebook")
        guides.change(
            guide,
            status="ready",
            filename=guide_worker.pipeline.filename(title, guide["id"]),
            sha256=hashlib.sha256(body).hexdigest(),
        )


def _take(queue: str) -> list[str]:
    sqs = _real_client("sqs")
    found = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10).get("Messages", [])
    for message in found:
        sqs.delete_message(QueueUrl=queue, ReceiptHandle=message["ReceiptHandle"])
    return [message["Body"] for message in found]


def worker(delay: float) -> None:
    while True:
        try:
            with lock:
                jobs, builds = _take(os.environ["QUEUE"]), _take(os.environ["GUIDE_QUEUE"])
            for body in jobs:
                if not body.startswith("remind#"):
                    threading.Thread(target=_advance, args=(body, delay)).start()
            for body in builds:
                threading.Thread(target=_build_guide, args=(body, delay)).start()
        except Exception as exc:  # A reset can swap the backend mid-poll.
            print(f"Simulated worker: {type(exc).__name__}: {exc}")
        time.sleep(0.5)


PICKER = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Dev sign-in</title>
<style>body{{font:16px system-ui;max-width:480px;margin:40px auto;padding:0 16px}}
a{{display:block;padding:14px;margin:10px 0;border:1px solid #ccc;border-radius:8px;
text-decoration:none;color:#235b4d}}small{{display:block;color:#666}}</style></head>
<body><h1>Dev sign-in</h1><p>Local stand-in for Google sign-in. Choose a test persona.</p>
{links}</body></html>"""


def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)

    @app.before_request
    def loopback_only():
        if not ipaddress.ip_address(request.remote_addr or "0.0.0.0").is_loopback:
            abort(403)

    @app.get("/config.json")
    def config():
        origin = request.host_url.rstrip("/")
        return jsonify(
            api=origin + "/api", login=origin + "/dev-login", client=CLIENT_ID, provider="Dev"
        )

    @app.get("/dev-login/oauth2/authorize")
    def authorize():
        args = request.args
        expected = request.host_url
        if (
            args.get("client_id") != CLIENT_ID
            or args.get("redirect_uri") != expected
            or args.get("response_type") != "code"
            or args.get("code_challenge_method") != "S256"
            or args.get("identity_provider") != "Dev"
            or not args.get("code_challenge")
        ):
            return "Invalid authorization request.", 400
        links = "".join(
            f'<a id="persona-{p.key}" href="/dev-login/choose?'
            f'{urlencode({**args, "persona": p.key})}">{p.label}<small>{p.email}</small></a>'
            for p in PERSONAS.values()
        )
        return PICKER.format(links=links)

    @app.get("/dev-login/choose")
    def choose():
        args = request.args
        persona = PERSONAS.get(args.get("persona", ""))
        if not persona or args.get("redirect_uri") != request.host_url:
            return "Unknown persona.", 400
        state = args.get("state", "")
        if not persona.member:
            return redirect(
                args["redirect_uri"]
                + "?"
                + urlencode(
                    {
                        "error": "access_denied",
                        "error_description": "PreSignUp failed with error Ask the library owner.",
                        "state": state,
                    }
                )
            )
        code = secrets.token_urlsafe(16)
        codes[code] = dict(
            persona=persona.key,
            challenge=args["code_challenge"],
            redirect=args["redirect_uri"],
            expires=time.time() + 300,
        )
        return redirect(args["redirect_uri"] + "?" + urlencode({"code": code, "state": state}))

    def issue(persona: str) -> str:
        access = "dev." + secrets.token_urlsafe(24)
        tokens[access] = persona
        return access

    @app.post("/dev-login/oauth2/token")
    def token():
        form = request.form
        if form.get("grant_type") == "refresh_token":
            persona = refresh_tokens.get(form.get("refresh_token", ""))
            if not persona or form.get("client_id") != CLIENT_ID:
                return jsonify(error="invalid_grant"), 400
            # Like Cognito without rotation, the reply has no new refresh token.
            return jsonify(access_token=issue(persona), token_type="Bearer", expires_in=3600)
        grant = codes.pop(form.get("code", ""), None)
        verifier = form.get("code_verifier", "").encode()
        if (
            not grant
            or grant["expires"] < time.time()
            or form.get("grant_type") != "authorization_code"
            or form.get("client_id") != CLIENT_ID
            or form.get("redirect_uri") != grant["redirect"]
            or _b64(hashlib.sha256(verifier).digest()) != grant["challenge"]
        ):
            return jsonify(error="invalid_grant"), 400
        refresh = "dev-refresh." + secrets.token_urlsafe(24)
        refresh_tokens[refresh] = grant["persona"]
        return jsonify(
            access_token=issue(grant["persona"]),
            refresh_token=refresh,
            token_type="Bearer",
            expires_in=3600,
        )

    @app.post("/dev-login/oauth2/revoke")
    def revoke():
        if request.form.get("client_id") != CLIENT_ID:
            return jsonify(error="invalid_client"), 400
        refresh_tokens.pop(request.form.get("token", ""), None)
        return "", 200

    @app.get("/dev-login/logout")
    def logout():
        if request.args.get("client_id") != CLIENT_ID:
            return "Invalid logout request.", 400
        return redirect(request.args.get("logout_uri") or "/")

    @app.route("/api/device/<path:path>", methods=["GET", "POST"])
    def device_api(path):
        os.environ["API"] = request.host_url + "api"
        event = {
            "requestContext": {"http": {"method": request.method}},
            "rawPath": "/device/" + path,
            "headers": {key.lower(): value for key, value in request.headers},
            "body": request.get_data(as_text=True),
        }
        with lock:
            result = devices.handler(event, None)
        bucket = f"https://{os.environ['BUCKET']}.s3.us-east-1.amazonaws.com/"
        body = result["body"].replace(bucket, request.host_url + "dev-s3/")
        return Response(body, result["statusCode"], content_type="text/plain")

    @app.route("/api/<path:path>", methods=["GET", "POST", "PATCH", "DELETE"])
    def proxy(path):
        header = request.headers.get("Authorization", "")
        persona = PERSONAS.get(tokens.get(header.removeprefix("Bearer "), ""))
        if not persona:
            return jsonify(message="Unauthorized"), 401
        event = {
            "requestContext": {
                "authorizer": {"jwt": {"claims": {"sub": persona.sub, "token_use": "access"}}},
                "http": {"method": request.method},
            },
            "rawPath": "/" + path,
            "body": request.get_data(as_text=True) or None,
            "queryStringParameters": request.args.to_dict() or None,
        }
        with lock:
            result = api.api(event, None)
            body = result["body"]
            if result["statusCode"] == 200:
                data = json.loads(body)
                # Presigned S3 URLs point at AWS; route the browser to the local stand-ins.
                if path == "uploads":
                    data["url"] = request.host_url + "dev-s3/upload"
                if "download" in data and path.startswith("dictionaries/"):
                    data["download"] = f"/dev-s3/dictionaries/{persona.sub}/{data['id']}/guide.mobi"
                elif "download" in data:
                    key = store.get(data["id"])["book"].removeprefix("books/")
                    data["download"] = "/dev-s3/books/" + key
                body = json.dumps(data)
        return Response(body, result["statusCode"], content_type="application/json")

    @app.post("/dev-s3/upload")
    def upload():
        key = request.form.get("key", "")
        file = request.files.get("file")
        if not key.startswith("uploads/") or not file:
            return "Bad upload.", 400
        with lock:
            store.books().put_object(Bucket=os.environ["BUCKET"], Key=key, Body=file.read())
        return "", 204

    @app.get("/dev-s3/books/<path:key>")
    def download(key):
        with lock:
            try:
                obj = store.books().get_object(Bucket=os.environ["BUCKET"], Key="books/" + key)
            except Exception:
                abort(404)
            data = obj["Body"].read()
        return Response(
            data,
            content_type="application/epub+zip",
            headers={"Content-Disposition": 'attachment; filename="book.epub"'},
        )

    @app.get("/dev-s3/dictionaries/<path:key>")
    def download_guide(key):
        with lock:
            try:
                obj = store.books().get_object(
                    Bucket=os.environ["BUCKET"], Key="dictionaries/" + key
                )
            except Exception:
                abort(404)
            data = obj["Body"].read()
        return Response(
            data,
            content_type="application/x-mobipocket-ebook",
            headers={"Content-Disposition": 'attachment; filename="character-guide.mobi"'},
        )

    @app.post("/dev/reset")
    def dev_reset():
        reset()
        return jsonify(ok=True)

    @app.post("/dev/expire")
    def dev_expire():
        tokens.clear()
        refresh_tokens.clear()
        return jsonify(ok=True)

    @app.post("/dev/expire-access")
    def dev_expire_access():
        tokens.clear()
        return jsonify(ok=True)

    @app.get("/dev/state")
    def dev_state():
        return jsonify(
            personas={k: {"email": p.email, "sub": p.sub} for k, p in PERSONAS.items()},
            sessions=len(refresh_tokens),
        )

    @app.get("/")
    def index():
        return send_from_directory(SITE, "index.html")

    @app.get("/<path:name>")
    def static_file(name):
        if (SITE / name).is_file():
            return send_from_directory(SITE, name)
        if name != "app.js" and (SHARED_STATIC / name).is_file():
            return send_from_directory(SHARED_STATIC, name)
        abort(404)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--worker-delay", type=float, default=1.0, help="Seconds per simulated job stage."
    )
    args = parser.parse_args()
    if not ipaddress.ip_address(args.host).is_loopback:
        parser.error("The dev server only binds to a loopback address.")
    reset()
    threading.Thread(target=worker, args=(args.worker_delay,), daemon=True).start()
    print(f"Library dev server: http://{args.host}:{args.port}/")
    create_app().run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
