"""Read a book in order with an LLM, noting how each character is introduced."""

import json
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import replace

import httpx

from .models import Character

API = "https://openrouter.ai/api/v1/chat/completions"
# Saved with extracted work, which is only reused while it matches: bump it when the prompt or schema changes what gets extracted.
PROMPT_VERSION = 1

# Kept short enough that one section, retries included, fits in a single Lambda run.
ATTEMPTS = 3
TIMEOUT = 120

PROMPT = """\
You maintain a character guide for someone reading a novel for the first time. You get the \
guide so far and the next passage. Return only what this passage adds.

Rules:
- Use only the passage. If you recognize the book, ignore what you know: anything beyond the \
passage is a spoiler, including hints that something will matter later.
- Include named fictional characters who appear or are discussed. Leave out real historical \
people mentioned in passing, authors, translators, publishers, places, ships and organizations.
- A cast list in the passage counts: include everyone on it.
- `who` is the first name listed in the character's guide entry, copied exactly, or the fullest \
form of their name for someone new. Look for an existing entry first: people are often called by \
surname, first name, title or nickname. People who share a surname are different people.
- `names`: forms of the name in this passage that the guide lacks, exactly as written, such as \
"Elizabeth Bennet", "Lizzy" and "Miss Bennet". No pronouns, and no descriptions such as "the \
captain".
- `identity`: who they are when introduced, such as role, occupation, relationships and \
allegiance, as noun phrases like "Retired teacher and neighbor of Tom Hale." Leave it empty for \
anyone whose guide entry already has one, but never for someone new.
- `text` is under 25 words, starts with a capital letter, and makes sense alone. Do not start it \
with the character's own name.
- `quote` is a passage of 4 to 20 consecutive words, copied exactly, that supports the text.
- Leave out characters with nothing new."""

FACTS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"text": {"type": "string"}, "quote": {"type": "string"}},
        "required": ["text", "quote"],
        "additionalProperties": False,
    },
}
PROPERTIES = {
    "who": {"type": "string"},
    "names": {"type": "array", "items": {"type": "string"}},
    "identity": FACTS,
}
SCHEMA = {
    "type": "object",
    "properties": {
        "characters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": PROPERTIES,
                "required": list(PROPERTIES),
                "additionalProperties": False,
            },
        }
    },
    "required": ["characters"],
    "additionalProperties": False,
}

Complete = Callable[[str, str], dict]


class ModelError(RuntimeError):
    """The language model could not be used. The message is safe to show."""


def openrouter(key: str, model: str, on_cost: Callable[[float], None] = lambda _: None) -> Complete:
    """Return a function that answers a prompt with JSON matching SCHEMA."""

    def complete(system: str, user: str) -> dict:
        problem = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                time.sleep(2**attempt)
            try:
                response = httpx.post(
                    API,
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        "response_format": {
                            "type": "json_schema",
                            "json_schema": {"name": "guide", "strict": True, "schema": SCHEMA},
                        },
                        "max_tokens": 16_000,
                        # Left alone, some models spend the whole answer on hidden reasoning.
                        "reasoning": {"effort": "medium"},
                        "usage": {"include": True},
                        # Uploaded books are private: skip providers that keep or train on them.
                        "provider": {"data_collection": "deny", "require_parameters": True},
                    },
                    timeout=TIMEOUT,
                )
            except httpx.TransportError as exc:
                problem = type(exc).__name__
                continue
            if response.status_code in (401, 402, 403, 404):
                raise ModelError(f"OpenRouter refused the request ({response.status_code}).")
            if response.status_code != 200:
                problem = f"status {response.status_code}"
                continue
            try:
                body = response.json()
                on_cost(float((body.get("usage") or {}).get("cost") or 0))
                result = json.loads(body["choices"][0]["message"]["content"])
                if all(item.keys() >= PROPERTIES.keys() for item in result["characters"]):
                    return result
                problem = "an unexpected answer"
            except (ValueError, LookupError, TypeError, AttributeError):
                # Providers also report upstream failures in a 200 response without choices.
                problem = "an unreadable answer"
        raise ModelError(f"OpenRouter kept failing ({problem}).")

    return complete


def read_section(characters: list[Character], text: str, complete: Complete) -> list[Character]:
    """Return the characters updated with what one section adds."""
    user = f"<guide>\n{_guide(characters)}\n</guide>\n\n<passage>\n{text}\n</passage>"
    return merge(characters, text, complete(PROMPT, user)["characters"])


def _guide(characters: list[Character]) -> str:
    lines = []
    for character in characters:
        entry = {"names": character.names + character.aliases, "identity": character.identity}
        lines.append(json.dumps(entry, ensure_ascii=False))
    return "\n".join(lines) or "(empty)"


def merge(characters: list[Character], text: str, updates: list[dict]) -> list[Character]:
    """Apply a model's answer, keeping only names and descriptions the text supports.

    Models remember famous books, so a description without a real quote may well be a spoiler.
    """
    result = list(characters)
    source = _plain(text)
    for update in updates:
        index = _find(result, update["who"])
        character = Character((), ()) if index is None else result[index]
        have = {_plain(name) for name in character.names + character.aliases}
        names = []
        for name in (update["who"], *update["names"]):
            # "acting captain Mara Vance" is a description in front of a name.
            name = re.sub(r"^(?:[a-z]\S*\s+)+(?=[^\Wa-z])", "", name.strip())
            taken = _find(result, name)
            if (
                _plain(name)
                and not name.islower()
                and _plain(name) not in have
                and taken in (None, index)
                and _contains(source, name)
            ):
                have.add(_plain(name))
                names.append(name)
        identity = tuple(
            fact["text"].strip()
            for fact in update["identity"]
            if fact["text"].strip() and _contains(source, fact["quote"])
        )
        if index is not None:
            result[index] = replace(
                character,
                identity=character.identity or identity,
                aliases=character.aliases + tuple(names),
            )
        elif names:
            result.append(Character(tuple(names), identity))
    return result


def _find(characters: list[Character], name: str) -> int | None:
    """Return the one entry known by a name, preferring entries listed under it."""
    name = _plain(name)
    first, other = set(), set()
    for index, character in enumerate(characters):
        names = [_plain(n) for n in character.names + character.aliases]
        if name and name in names:
            (first if names[0] == name else other).add(index)
    for matches in (first, other):
        if len(matches) == 1:
            return matches.pop()
    return None


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"\w+", re.sub(r"['’ʼ]", "", text)))


def _contains(source: str, quote: str) -> bool:
    quote = _plain(quote)
    return bool(quote) and f" {quote} " in f" {source} "
