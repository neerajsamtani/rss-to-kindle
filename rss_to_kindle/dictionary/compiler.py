"""Write the OPF and entry markup that a Kindle dictionary compiler takes as input."""

import re
import unicodedata
from html import escape
from pathlib import Path

from .models import Character

INDEX = "characters"
# Forms of address, which would open one arbitrary holder of the title.
TITLES = frozenset(
    "admiral aunt brother captain chairman chief colonel commander commissar commissioner count "
    "countess czar da de del der di director doctor don dr duchess duke emperor empress father first "
    "general governor great inspector judge king la lady le lieutenant lord madam madame major "
    "marshal master mayor minister miss mister mother mr mrs ms my old officer pope president prince "
    "princess prof professor queen representative rev reverend saint second secretary senator sergeant "
    "sheriff sir sister st the third uncle van von young".split()
)


def lookup_key(label: str) -> str:
    """Fold a label the way a Kindle does when it compares it with a tapped word."""
    label = re.sub(r"['’ʼ]s$", "", label.strip(), flags=re.IGNORECASE)
    label = label.casefold().replace("æ", "ae").replace("œ", "oe")
    decomposed = unicodedata.normalize("NFKD", label)
    kept = "".join(c for c in decomposed if c.isalnum() or c.isspace())
    return " ".join(kept.split())


def entries(characters: list[Character]) -> str:
    """Render one entry per character, plus one per name that several characters share."""
    owners: dict[str, list[int]] = {}
    spelling: dict[str, str] = {}

    def claim(label: str, index: int) -> None:
        key = lookup_key(label)
        if key:
            spelling.setdefault(key, label)
            if index not in owners.setdefault(key, []):
                owners[key].append(index)

    # Tapping "Luo Ji" selects one word, so each part has to work too. Whole names go first:
    # someone actually called "Zhang" should lead the entry that all the Zhangs share.
    for index, character in enumerate(characters):
        for name in _names(character):
            claim(name, index)
    for index, character in enumerate(characters):
        for name in character.names:
            for part in _parts(name):
                claim(part, index)

    # A later name works only where it points to one person. Listed under a surname they came to
    # share, it would give away, say, a marriage.
    later: dict[str, dict[int, str]] = {}
    for index, character in enumerate(characters):
        for alias in character.aliases:
            for label in (alias, *_parts(alias)):
                if not _is_title(label):
                    later.setdefault(lookup_key(label), {}).setdefault(index, label)
    for key, holders in later.items():
        if len(holders) == 1 and key not in owners:
            ((index, label),) = holders.items()
            claim(label, index)

    # A tap opens a single entry, so a shared name needs one entry listing every match.
    grouped: dict[tuple[int, ...], list[str]] = {}
    for key, indexes in owners.items():
        grouped.setdefault(tuple(indexes), []).append(spelling[key])
    return "\n".join(
        _entry(labels, [characters[i] for i in indexes]) for indexes, labels in grouped.items()
    )


def _names(character: Character) -> tuple[str, ...]:
    """Drop bare titles, except for someone known by nothing else, such as "My Lord"."""
    return tuple(n for n in character.names if not _is_title(n)) or character.names


def _is_title(name: str) -> bool:
    return set(lookup_key(name).split()) <= TITLES


def _parts(name: str) -> list[str]:
    words = name.split()
    if len(words) < 2:
        return []
    # What precedes a title belongs to it: only "Raeder" in "Screening Officer Raeder".
    titles = [i for i, word in enumerate(words) if _is_title(word) and i < len(words) - 1]
    words = words[titles[-1] + 1 :] if titles else words
    return [w for w in words if w[0].isupper() and len(w) > 1 and not _is_title(w)]


def _entry(labels: list[str], matches: list[Character]) -> str:
    forms = "".join(f'<idx:iform value="{escape(label)}"/>' for label in labels[1:])
    inflections = f"<idx:infl>{forms}</idx:infl>" if forms else ""
    body = "".join(_describe(match, brief=len(matches) > 1) for match in matches)
    return (
        f'<idx:entry name="{INDEX}" scriptable="yes" spell="yes">'
        f'<idx:orth value="{escape(labels[0])}">{inflections}</idx:orth>{body}</idx:entry><hr/>'
    )


def _describe(character: Character, brief: bool) -> str:
    """Fit a character in the lookup popup, which shows only a few lines."""
    names = _names(character)
    # The name the book introduced them by; later ones often just add a rank.
    heading = names[0]
    if brief:
        text = escape(character.identity[0], quote=False)
        return f"<p><b>{escape(heading, quote=False)}</b>: {text}</p>"
    words = set(lookup_key(heading).split())
    others = [n for n in names if not words >= (w := set(lookup_key(n).split())) and not words <= w]
    lines = [f"<b>{escape(heading, quote=False)}</b>"]
    if others:
        lines.append(f"<i>Also: {escape(', '.join(others[:5]), quote=False)}</i>")
    lines.append(escape(" ".join(character.identity[:3]), quote=False))
    return "".join(f"<p>{line}</p>" for line in lines)


def write_sources(
    directory: Path, identifier: str, title: str, characters: list[Character], language: str
) -> Path:
    """Write the dictionary sources and return the OPF path.

    The language must match the book's own tag, or the Kindle won't offer the dictionary.
    """
    content = entries(characters)
    if not content:
        raise ValueError("The dictionary has no characters to show.")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "entries.html").write_text(
        '<html xmlns:idx="https://kindlegen.s3.amazonaws.com/AmazonKindlePublishingGuidelines.pdf"'
        ' xmlns:mbp="https://kindlegen.s3.amazonaws.com/AmazonKindlePublishingGuidelines.pdf">'
        '<head><meta http-equiv="Content-Type" content="text/html; charset=utf-8"/></head>'
        f"<body><mbp:frameset>\n{content}\n</mbp:frameset></body></html>",
        encoding="utf-8",
    )
    opf = directory / "dictionary.opf"
    opf.write_text(
        f"""<?xml version="1.0" encoding="utf-8"?>
<package version="2.0" xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid">
  <metadata>
    <dc-metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
      <dc:identifier id="uid">{escape(identifier)}</dc:identifier>
      <dc:title>{escape(title)}</dc:title>
      <dc:creator>rss-to-kindle</dc:creator>
      <dc:language>{escape(language)}</dc:language>
      <dc:subject>Dictionaries</dc:subject>
    </dc-metadata>
    <x-metadata>
      <DictionaryInLanguage>{escape(language)}</DictionaryInLanguage>
      <DictionaryOutLanguage>{escape(language)}</DictionaryOutLanguage>
      <DefaultLookupIndex>{INDEX}</DefaultLookupIndex>
    </x-metadata>
  </metadata>
  <manifest>
    <item id="entries" href="entries.html" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="entries"/></spine>
</package>
""",
        encoding="utf-8",
    )
    return opf
