from dataclasses import dataclass


@dataclass(frozen=True)
class Character:
    """How the book introduces someone."""

    names: tuple[str, ...]
    identity: tuple[str, ...]
    # Names the book uses later. A name can be a spoiler too, so these open the entry without
    # being shown in it.
    aliases: tuple[str, ...] = ()
