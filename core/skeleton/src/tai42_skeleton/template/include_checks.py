"""The use check of what one render includes: a name a text holds is asked of that text's owner.

A text holds the names it includes, extends or imports by a literal: each is checked as the owner of
the text that names it, link by link down the includes; an inline text's owner is that of the record
that holds it, or the reader. A name an expression gives is held by no text: it is checked as the reader's.
"""

from __future__ import annotations

from tai42_contract.ownership import HeldNameGoneError

from tai42_skeleton.template.stored_uses import StoredUses


class IncludeChecks:
    """The includes of one render, each checked by ``uses``.

    ``text_id`` is the stored text rendered, ``None`` for an inline one, and ``names`` the store keys
    it names by a literal. :meth:`loaded` adds each text the render includes with the names it holds.
    """

    def __init__(self, uses: StoredUses, text_id: str | None, names: frozenset[str]) -> None:
        """Start with the text rendered; the engine knows it as ``None``, having compiled it with no name."""
        self._uses = uses
        self._held: dict[str | None, tuple[str | None, frozenset[str]]] = {None: (text_id, names)}
        self._gone: dict[str, str] = {}

    def loaded(self, name: str, names: frozenset[str]) -> None:
        """Note that the render includes the text ``name``, which names ``names`` by a literal."""
        self._held[name] = (name, names)

    async def check(self, name: str, naming: str | None) -> None:
        """Assert the include ``name`` of the text ``naming`` may be used; one not there is ``FileNotFoundError``."""
        self._gone.pop(name, None)
        text_id, names = self._held[naming]
        if name not in names:
            await self._uses.check(name)
            return
        try:
            await self._uses.check_held(name, text_id)
        except HeldNameGoneError as exc:
            self._gone[name] = str(exc)
            raise

    def missing(self, name: str) -> str:
        """Why the render ends at the include ``name`` it did not find."""
        return self._gone.get(name, f"its include {name!r} is not stored")


__all__ = ["IncludeChecks"]
