"""Library providers for a test: one that gives each owner a view of its own, and one whose library does not build."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import override

from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, build_library
from tai42_kit.utils.data.jq_library_provider import JqLibraryProvider, bind_library_provider

__all__ = ["BrokenLibrary", "OwnerViews", "provider_bound"]


class OwnerViews(JqLibraryProvider):
    """Each owner of ``files`` views a library of the one file named after it; every other principal views none.

    ``asked`` is each principal a view was asked of, in order.
    """

    def __init__(self, **files: str) -> None:
        """Build the library of each owner's text."""
        self._views = {owner: build_library({owner: text}) for owner, text in files.items()}
        self.asked: list[str | None] = []

    @override
    async def view_of(self, owner: str | None) -> JqLibrary:
        """The library of ``owner``'s own file."""
        self.asked.append(owner)
        return NO_LIBRARY if owner is None else self._views.get(owner, NO_LIBRARY)

    @override
    def note_reads(self, files: Iterable[str]) -> None:
        """Nothing is recorded."""


class BrokenLibrary(JqLibraryProvider):
    """A provider whose library is refused."""

    @override
    async def view_of(self, owner: str | None) -> JqLibrary:
        """Raise the refusal."""
        raise JqLibraryError("jq library defs call each other in a cycle")

    @override
    def note_reads(self, files: Iterable[str]) -> None:
        """No composition reaches a file of a library that does not build."""
        raise AssertionError(files)


@contextmanager
def provider_bound[P: JqLibraryProvider](provider: P) -> Iterator[P]:
    """Inside the block the kit asks ``provider`` for the library."""
    replaced = bind_library_provider(provider)
    try:
        yield provider
    finally:
        bind_library_provider(replaced)
