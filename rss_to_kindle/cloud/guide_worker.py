"""Build character guides on their own queue, so slow model calls never delay deliveries."""

import hashlib
import os
import tempfile
from pathlib import Path

from botocore.exceptions import ClientError

from ..config import DICTIONARY_MODEL
from ..dictionary import pipeline
from ..dictionary.characters import ModelError, openrouter
from ..dictionary.epub import BookError, read_book
from . import access, guides, preferences, store

# Books cost real money to read, so refuse anything far longer than a novel.
MAX_SECTIONS = 200
# Leave time for one more section, including its retries, and for compiling.
RESERVE_MS = 420_000


class Removed(Exception):
    """The reader removed this guide."""


class OutOfTime(Exception):
    """Another invocation has to continue from the saved work."""


def read(key: str) -> bytes | None:
    try:
        obj = store.books().get_object(Bucket=os.environ["BUCKET"], Key=key)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return None
        raise
    return obj["Body"].read()


def write(guide: dict, name: str, data: bytes, kind: str) -> None:
    store.books().put_object(
        Bucket=os.environ["BUCKET"],
        Key=guides.file_key(guide, name),
        Body=data,
        ContentType=kind,
    )


def update(guide: dict, **fields) -> None:
    if not guides.change(guide, **fields):
        raise Removed


def build(guide: dict, remaining) -> None:
    user = guide["owner"]
    key = preferences.secrets(user, preferences.profile(user)).get("openrouter_key")
    if not access.member(user) or not key:
        raise ModelError("Add your OpenRouter API key in Settings, then try again.")
    data = read(f"uploads/{user}/{guide['upload']}")
    if not data:
        raise BookError("The upload has expired. Send the book again.")
    book = read_book(data)
    if len(book.sections) > MAX_SECTIONS:
        raise BookError("This book is too long for a character guide.")
    title = guide["title"] or book.title[:200]
    cached = read(guides.file_key(guide, "characters.json"))

    def save(work: str) -> None:
        write(guide, "characters.json", work.encode(), "application/json")

    def progress(done: int, total: int) -> None:
        update(guide, status="reading", title=title, done=done, total=total)
        if remaining() < RESERVE_MS:
            raise OutOfTime

    characters = pipeline.extract(
        book,
        DICTIONARY_MODEL,
        openrouter(key, DICTIONARY_MODEL),
        cached.decode() if cached else None,
        save,
        progress,
    )
    update(guide, status="building", title=title)
    if not characters:
        raise BookError("No named characters appear in this book.")
    with tempfile.TemporaryDirectory() as temp:
        target = Path(temp) / "guide.mobi"
        pipeline.compile_dictionary(
            characters, title, guide["id"][:16], book.language, target, pipeline.find_compiler()
        )
        output = target.read_bytes()
    write(guide, "guide.mobi", output, "application/x-mobipocket-ebook")
    update(
        guide,
        status="ready",
        filename=pipeline.filename(title, guide["id"]),
        sha256=hashlib.sha256(output).hexdigest(),
    )
    # The saved work is only needed to resume.
    store.books().delete_object(
        Bucket=os.environ["BUCKET"], Key=guides.file_key(guide, "characters.json")
    )


def worker(event, context) -> None:
    (record,) = event["Records"]
    guide = guides.table().get_item(Key={"id": record["body"]}, ConsistentRead=True).get("Item")
    if not guide or guide["status"] not in guides.ACTIVE:
        return
    try:
        try:
            build(guide, context.get_remaining_time_in_millis)
        except OutOfTime:
            guides.dispatch(guide)
        except (BookError, ModelError) as exc:
            update(guide, status="failed", error=str(exc)[:512])
    except Removed:
        # Whatever was written since the reader removed it would otherwise stay forever.
        guides.delete_files(guide)
    except Exception as exc:
        print(f"Guide {guide['id']} failed at {guide['status']} ({type(exc).__name__})")
        if int(record["attributes"]["ApproximateReceiveCount"]) >= 3:
            guides.change(guide, status="failed", error="The guide could not be built. Try again.")
        # The original message could quote the book, so keep it out of the logs.
        raise RuntimeError("Guide generation failed") from None
