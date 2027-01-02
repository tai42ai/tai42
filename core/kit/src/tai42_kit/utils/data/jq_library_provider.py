"""Which jq library the programs of a context compose with: the view its door bound, and where the kit takes it from.

A door binds a principal's view for the programs it runs (:func:`bound_view`, asking the bound
:class:`JqLibraryProvider`; :func:`pinned`); with none bound nothing is composed (:func:`current_library`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Protocol, override

from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary

__all__ = [
    "JqLibraryProvider",
    "bind_library_provider",
    "bound_view",
    "current_library",
    "note_library_reads",
    "pinned",
]


class JqLibraryProvider(Protocol):
    """Where the kit takes an owner's view of the library from, and tells which library files a composition used."""

    async def view_of(self, owner: str | None) -> JqLibrary:
        """The library the programs of a thing ``owner`` holds compose with.

        Raises the error of a library that does not build.
        """
        ...

    def note_reads(self, files: Iterable[str]) -> None:
        """Record that the work in progress used the defs of ``files``."""
        ...


class _NoLibrary(JqLibraryProvider):
    """The provider of a process with no library: every view is :data:`NO_LIBRARY`."""

    @override
    async def view_of(self, owner: str | None) -> JqLibrary:
        return NO_LIBRARY

    @override
    def note_reads(self, files: Iterable[str]) -> None:
        """Nothing is recorded: no composition reaches a file."""


_provider: JqLibraryProvider = _NoLibrary()
_pinned: ContextVar[JqLibrary | None] = ContextVar("jq_library_pinned", default=None)


def bind_library_provider(provider: JqLibraryProvider) -> JqLibraryProvider:
    """Make ``provider`` the one the kit asks for the library; returns the provider it replaces."""
    global _provider
    replaced, _provider = _provider, provider
    return replaced


@contextmanager
def pinned(library: JqLibrary) -> Iterator[None]:
    """Inside the block, every composition in this context uses ``library``."""
    token = _pinned.set(library)
    try:
        yield
    finally:
        _pinned.reset(token)


@asynccontextmanager
async def bound_view(owner: str | None) -> AsyncIterator[None]:
    """Inside the block, every composition in this context uses the provider's view of ``owner``.

    The view is asked for on entry, so a library that does not build raises there.
    """
    with pinned(await _provider.view_of(owner)):
        yield


async def current_library() -> JqLibrary:
    """The library this context composes with; raises ``RuntimeError`` where no block binds one."""
    library = _pinned.get()
    if library is None:
        raise RuntimeError("no view of the jq library is bound: a jq program composes in the view its door binds")
    return library


def note_library_reads(files: Iterable[str]) -> None:
    """Report the library ``files`` whose defs a program carried to the provider's ``note_reads``."""
    if files:
        _provider.note_reads(files)
