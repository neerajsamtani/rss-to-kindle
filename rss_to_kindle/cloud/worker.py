import os
import smtplib
import ssl
import time
from dataclasses import replace
from email.message import EmailMessage
from urllib.parse import quote

from botocore.exceptions import ClientError

from ..dictionary.epub import BookError, read_book, retitle
from ..extractor import (
    EmptyArticleError,
    LoginRequiredError,
    SubscriptionRequiredError,
    extract_url_article,
)
from ..fetcher import MAX_PDF_BYTES, HTTPStatusError, UnsafeURL, is_pdf
from ..kindle import build_epub, epub_message
from ..pdf import extract_pdf_article
from . import access, preferences, store


def prepare(job: dict, config: dict) -> tuple[str, bytes]:
    def stage(status):
        if status != job["status"]:
            store.update(job, status)

    if "original" in job:
        original = store.owned(job["history"], job["original"])
        if not original or original.get("expires", 0) <= time.time():
            raise EmptyArticleError("The original book is unavailable.")
        obj = store.books().get_object(Bucket=os.environ["BUCKET"], Key=original["book"])
        return original["title"], obj["Body"].read()
    if "upload" in job:
        obj = store.books().get_object(
            Bucket=os.environ["BUCKET"], Key=f"uploads/{job['history']}/{job['upload']}"
        )
        data = obj["Body"].read(MAX_PDF_BYTES + 1)
        if len(data) > MAX_PDF_BYTES:
            raise EmptyArticleError("Upload a file up to 50 MiB.")
        if data.startswith(b"PK"):
            try:
                book = read_book(data)
                title = job.get("title") or book.title[:512]
                return title, data if title == book.title[:512] else retitle(data, title)
            except BookError as exc:
                raise EmptyArticleError(str(exc)) from None
        if not is_pdf(data, ""):
            raise EmptyArticleError("Upload a valid PDF or EPUB.")
        stage("extracting")
        article = extract_pdf_article(data, "upload.pdf")
        article = replace(article, title=job.get("title") or article.title)
    else:
        config.update({k: v for k, v in job.items() if k.startswith("feed_")})
        article = extract_url_article(job["url"], config, on_stage=stage)
    stage("building")
    return article.title[:512], build_epub(article)


def deliver(job: dict, config: dict, title: str, data: bytes) -> None:
    sender, recipient = config["sender_email"], config["kindle_email"]
    msg = epub_message(title, data, recipient, sender)
    with smtplib.SMTP(preferences.GMAIL, 587, timeout=30) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(sender, config["sender_password"])
        store.update(job, "sending")
        server.send_message(msg)
    store.update(job, "sent")


def remind(user):
    member = access.member(user)
    info = preferences.profile(user)
    warnings = preferences.warnings(info)
    if not member or not info.get("notify") or not warnings:
        return
    now = int(time.time())
    key = "notified#" + user
    if (store.get(key) or {}).get("last", 0) > now - 86400:
        return
    msg = EmailMessage()
    msg["Subject"] = "RSS to Kindle · Renew Substack access"
    msg["From"] = info["sender_email"]
    msg["To"] = member["email"]
    msg.set_content(
        "\n".join(warnings) + "\n\nUpdate your cookies and dates in Settings → Substack access."
    )
    password = preferences.secrets(user, info)["sender_password"]
    with smtplib.SMTP(preferences.GMAIL, 587, timeout=30) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(info["sender_email"], password)
        if not access.member(user) or preferences.profile(user) != info:
            return
        # Reserve before SMTP acceptance so concurrent checks and ambiguous failures
        # cannot produce duplicate mail. A later check can try again after 24 hours.
        table = store.jobs()
        try:
            table.put_item(
                Item={"id": key, "last": now},
                ConditionExpression="attribute_not_exists(id) OR #last <= :cutoff",
                ExpressionAttributeNames={"#last": "last"},
                ExpressionAttributeValues={":cutoff": now - 86400},
            )
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            return
        server.send_message(msg)


def process(job: dict) -> None:
    user = job["history"]
    info = preferences.profile(user)
    if (
        user == "all"
        or not access.member(user)
        or job["mode"] != preferences.mode(info)
        or job.get("revision", 0) != info.get("revision", 0)
    ):
        store.update(job, "failed", error="Delivery mode changed. Submit a new request.")
        return
    config = {**info, **preferences.secrets(user, info)}
    title, data = prepare(job, config)
    key = f"books/{user}/{job['id']}.epub"
    store.books().put_object(
        Bucket=os.environ["BUCKET"],
        Key=key,
        Body=data,
        ContentType="application/epub+zip",
        ContentDisposition=f"attachment; filename*=UTF-8''{quote(title[:100], safe='')}.epub",
    )
    store.update(job, "building", title=title, book=key, expires=int(time.time()) + 30 * 86400)
    if job["mode"] == "preview":
        store.update(job, "ready")
    else:
        if not access.member(user) or preferences.profile(user) != info:
            store.update(job, "failed", error="Settings changed before delivery.")
            return
        deliver(job, config, title, data)


def worker(event, context) -> None:
    # The event source mapping deliberately uses one message per invocation.
    (record,) = event["Records"]
    if record["body"].startswith("remind#"):
        try:
            remind(record["body"].removeprefix("remind#"))
        except Exception:
            raise RuntimeError("Cookie reminder failed") from None
        return
    attempt = int(record["attributes"]["ApproximateReceiveCount"])
    job = store.claim(record["body"], attempt)
    if not job:
        return
    try:
        process(job)
    except (EmptyArticleError, LoginRequiredError, SubscriptionRequiredError, UnsafeURL) as exc:
        store.update(job, "failed", error=str(exc)[:512])
    except Exception as exc:
        print(f"Job {job['id']} failed at {job['status']} ({type(exc).__name__})")
        if job["status"] == "sending":
            if isinstance(
                exc,
                smtplib.SMTPRecipientsRefused | smtplib.SMTPDataError | smtplib.SMTPSenderRefused,
            ) or (
                isinstance(exc, ClientError)
                and exc.response["ResponseMetadata"]["HTTPStatusCode"] < 500
            ):
                store.update(
                    job, "failed", error="Email rejected. Check sender, recipient and size."
                )
            else:
                store.update(job, "uncertain", error=store.UNCERTAIN)
            return
        if (
            isinstance(exc, HTTPStatusError)
            and exc.status_code < 500
            and exc.status_code not in (408, 429)
        ):
            store.update(job, "failed", error=f"Article returned HTTP {exc.status_code}.")
            return
        exhausted = attempt >= 3
        store.update(
            job,
            "failed" if exhausted else "retrying",
            error="Processing failed. Check the source and delivery settings."
            if exhausted
            else "Temporary error. A retry is scheduled.",
        )
        raise RuntimeError("Processing failed before sending") from None
