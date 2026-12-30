"""The per-kind save rules the versioned-document restore runs before it writes a document.

The versioned-document store is body-opaque and kind-agnostic, so a kind that has save rules
registers a checker opener here, keyed by its ``kind``. The restore opens the checker of each
kind it is about to write before it opens its own connection, runs it over the row and the ACTIVE
version body of each document of that kind, and closes it after the import committed (or failed). A
kind with no registered opener restores with no save rule run.

The checker is opened around the import rather than called per document because what it judges
must not change before the import commits: the preset kind's checker is one binding save region,
which holds the states attachments its documents' bindings are judged against. A second kind that
carries door bindings shares that region (one opener for the binding kinds) rather than opening
its own: two regions cannot be held by one task, as the second would wait on the first's lock.

A registered check runs only the rules whose verdict depends on the document itself (its row, its
body, and the stores the sections restored before it fill): the restore's import loop registers
nothing in the live process registries, so a rule judging the body against them would restore
the same document differently on a fresh and on a live deployment.

A check refuses a document by raising a ``ValueError`` or a binding refusal of the states store
(the restore skips that document and reports it); any other error is a store or transport
failure that fails the section.

A kind may register how one of its stored bodies is read. The restore then reads every version body
of a document it writes, a deleted document's too: the active version failing refuses the document,
another failing leaves that version out, each reported. The bodies of any other kind are not read.

A kind whose documents are deployment-wide configurations registers how a document is read as
one: its name, as a refusal prints it, and the stored-file references its active body names. The
restore holds every file its documents name, in one hold through its commit, and refuses a
document naming one that is no stored file or not shared with everyone; a ``ValueError`` from
reading the configuration is the document's refusal.

A kind whose documents only record what happened elsewhere registers as history-only: a live one
that stands is left alone by every restore. A kind whose live documents something else has read
registers what runs once a restore that added one, or changed one's active text, has committed: it
is told their names, and what it answers is the section report's: its lines the ``notes``, its
failures ``errors``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning.models import DocumentRecord

#: A restore check: called with the document row and its active version body.
RestoreChecker = Callable[[DocumentRecord, dict[str, Any]], Awaitable[None]]

#: Opens a kind's restore checker for one import; it closes after the import's commit.
RestoreCheckOpener = Callable[[], AbstractAsyncContextManager[RestoreChecker]]

_openers: dict[str, RestoreCheckOpener] = {}


def register_restore_check(kind: str, open_checker: RestoreCheckOpener) -> None:
    """Register ``open_checker`` as the restore checker opener of ``kind``; a second one for a kind raises."""
    if kind in _openers:
        raise ValueError(f"a restore check for versioned-document kind {kind!r} is already registered")
    _openers[kind] = open_checker


def restore_check_opener(kind: str) -> RestoreCheckOpener | None:
    """The restore checker opener registered for ``kind``, or ``None`` when the kind registers none."""
    return _openers.get(kind)


@dataclass(frozen=True)
class BodyReader:
    """How a kind reads a stored version body: ``read`` raises ``ValidationError`` for one ``model`` refuses."""

    model: type[BaseModel]
    read: Callable[[dict[str, Any]], BaseModel]


_body_readers: dict[str, BodyReader] = {}


def register_body_reader(kind: str, reader: BodyReader) -> None:
    """Register ``reader`` as how ``kind``'s stored version bodies are read; a second one for a kind raises."""
    if kind in _body_readers:
        raise ValueError(f"a body reader for versioned-document kind {kind!r} is already registered")
    _body_readers[kind] = reader


def body_reader(kind: str) -> BodyReader | None:
    """The body reader registered for ``kind``, or ``None`` when the kind registers none."""
    return _body_readers.get(kind)


#: A configuration read from a document row and its active version body: its name and the references it names.
ConfigurationReader = Callable[[DocumentRecord, dict[str, Any]], tuple[str, list[TemplateRef]]]

_readers: dict[str, ConfigurationReader] = {}


def register_configuration_reader(kind: str, reader: ConfigurationReader) -> None:
    """Register ``reader`` as how ``kind``'s documents are read as configurations; a second one for one kind raises."""
    if kind in _readers:
        raise ValueError(f"a configuration reader for versioned-document kind {kind!r} is already registered")
    _readers[kind] = reader


def configuration_reader(kind: str) -> ConfigurationReader | None:
    """The configuration reader registered for ``kind``, or ``None`` when the kind's documents are no configurations."""
    return _readers.get(kind)


_history_only: set[str] = set()


def register_history_only(kind: str) -> None:
    """Register ``kind`` as one whose documents only record what happened elsewhere; a second time raises."""
    if kind in _history_only:
        raise ValueError(f"versioned-document kind {kind!r} is already registered as history only")
    _history_only.add(kind)


def is_history_only(kind: str) -> bool:
    """Whether a restore leaves a standing live document of ``kind`` alone in every mode."""
    return kind in _history_only


@dataclass(frozen=True)
class RestoredLive:
    """The names of a kind's live documents a restore added, and of those whose active text it changed."""

    added: Sequence[str]
    changed: Sequence[str]


@dataclass(frozen=True)
class AfterRestoreOutcome:
    """The lines a person reads about what a step did, and its failures, each one record's, whole."""

    notes: Sequence[str] = ()
    errors: Sequence[str] = ()


#: What runs once a restore that wrote live documents of a kind has committed. A failure the step tells is one
#: of the outcome's ``errors``, and the step goes on past it.
AfterRestore = Callable[[RestoredLive], Awaitable[AfterRestoreOutcome]]

_after_restore: dict[str, AfterRestore] = {}


def register_after_restore(kind: str, run: AfterRestore) -> None:
    """Register ``run`` as what follows a committed restore of ``kind``'s live documents; a second one raises."""
    if kind in _after_restore:
        raise ValueError(f"an after-restore step for versioned-document kind {kind!r} is already registered")
    _after_restore[kind] = run


def after_restore(kind: str) -> AfterRestore | None:
    """What follows a committed restore of ``kind``'s live documents, or ``None`` when the kind registers nothing."""
    return _after_restore.get(kind)


__all__ = [
    "AfterRestore",
    "AfterRestoreOutcome",
    "BodyReader",
    "ConfigurationReader",
    "RestoreCheckOpener",
    "RestoreChecker",
    "RestoredLive",
    "after_restore",
    "body_reader",
    "configuration_reader",
    "is_history_only",
    "register_after_restore",
    "register_body_reader",
    "register_configuration_reader",
    "register_history_only",
    "register_restore_check",
    "restore_check_opener",
]
