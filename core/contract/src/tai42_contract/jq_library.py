"""What the jq library takes from outside its files: a function as its jq text."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FunctionText:
    """A function a jq library takes as its text, unread until a program calls it."""

    name: str
    arity: int
    text: str
    """Its jq text, ``def`` to ``;``."""
    source: str
    """What it comes from, as a message names it."""
    owner: str | None = None
    """The principal whose view of the library its calls are read in; ``None`` for the view it is composed in."""

    @property
    def key(self) -> str:
        """Its ``name/arity``."""
        return f"{self.name}/{self.arity}"
