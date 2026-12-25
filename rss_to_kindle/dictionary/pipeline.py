"""Turn an EPUB into a character dictionary, reusing earlier work on the same book."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from .characters import PROMPT_VERSION, Complete, read_section
from .compiler import write_sources
from .epub import Book
from .models import Character


def book_id(epub: bytes) -> str:
    return hashlib.sha256(epub).hexdigest()


def _settings(model: str) -> str:
    return f"{model} {PROMPT_VERSION}"


def dump(characters: list[Character], done: int, model: str) -> str:
    cast = [asdict(c) for c in characters]
    work = {"settings": _settings(model), "done": done, "characters": cast}
    return json.dumps(work, ensure_ascii=False)


def load(text: str, model: str) -> tuple[list[Character], int]:
    """Return saved characters and how many sections they cover, if made the same way."""
    data = json.loads(text)
    if data["settings"] != _settings(model):
        return [], 0
    characters = [
        Character(tuple(c["names"]), tuple(c["identity"]), tuple(c["aliases"]))
        for c in data["characters"]
    ]
    return characters, data["done"]


def extract(
    book: Book,
    model: str,
    complete: Complete,
    cached: str | None,
    save: Callable[[str], None],
    progress: Callable[[int, int], None] = lambda done, total: None,
) -> list[Character]:
    """Read the book, saving after each section so an interrupted run can resume.

    `progress` runs before each section and can raise to stop there without losing work.
    """
    characters, done = load(cached, model) if cached else ([], 0)
    total = len(book.sections)
    for section in range(done, total):
        progress(section, total)
        characters = read_section(characters, book.sections[section], complete)
        save(dump(characters, section + 1, model))
    return [c for c in characters if c.identity]


def find_compiler() -> str:
    compiler = os.getenv("KINDLING_CLI") or shutil.which("kindling-cli")
    if not compiler:
        raise FileNotFoundError(
            "Install kindling-cli from https://github.com/open-greek/kindling/releases, "
            "or set KINDLING_CLI to its path."
        )
    return compiler


def filename(title: str, identifier: str) -> str:
    """A name the Kindle client accepts, unique to the guide."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-")
    return "-".join(filter(None, ("character-guide", slug, identifier[:8]))) + ".mobi"


def compile_dictionary(
    characters: list[Character],
    title: str,
    identifier: str,
    language: str,
    target: Path,
    compiler: str,
) -> None:
    with tempfile.TemporaryDirectory() as temp:
        opf = write_sources(
            Path(temp), f"characters-{identifier}", f"Characters: {title}", characters, language
        )
        built = Path(temp) / "dictionary.mobi"
        result = subprocess.run(
            [compiler, "build", str(opf), "-o", str(built)],
            env={**os.environ, "KINDLING_STRICT_ENTRIES": "1"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode or not built.exists():
            raise RuntimeError("The dictionary compiler failed:\n" + result.stderr[-2000:])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(built, target)
