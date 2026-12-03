"""The per-kind save rules the versioned-document restore runs before it writes a document.

The versioned-document store is body-opaque and kind-agnostic, so a kind that has save rules
registers them here, keyed by its ``kind``; the restore runs the kind's check over the row and the
ACTIVE version body of each document it is about to write. A kind with no registered check restores
unchecked.

A registered check runs only the rules whose verdict depends on the document itself (its row, its
body, and the stores the sections restored before it fill): the restore's import loop registers
nothing in the live process registries, so a rule judging the body against them would restore
the same document differently on a fresh and on a live deployment.

A check refuses a document by raising a ``ValueError`` or a binding refusal of the states store
(the restore skips that document and reports it); any other error is a store or transport
failure that fails the section.

A kind whose documents are deployment-wide configurations registers how a document is read as
one: its name, as a refusal prints it, and the stored-file references its active body names. The
restore holds every file its documents name, in one hold through its commit, and refuses a
document naming one that is no stored file or not shared with everyone; a ``ValueError`` from
reading the configuration is the document's refusal.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from tai42_contract.tools import TemplateRef
from tai42_contract.versioning.models import DocumentRecord

#: A restore check: called with the document row and its active version body.
RestoreCheck = Callable[[DocumentRecord, dict[str, Any]], Awaitable[None]]

_checks: dict[str, RestoreCheck] = {}


def register_restore_check(kind: str, check: RestoreCheck) -> None:
    """Register ``check`` as the restore check of ``kind``; a second registration for one kind raises."""
    if kind in _checks:
        raise ValueError(f"a restore check for versioned-document kind {kind!r} is already registered")
    _checks[kind] = check


def restore_check(kind: str) -> RestoreCheck | None:
    """The restore check registered for ``kind``, or ``None`` when the kind registers none."""
    return _checks.get(kind)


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


__all__ = [
    "ConfigurationReader",
    "RestoreCheck",
    "configuration_reader",
    "register_configuration_reader",
    "register_restore_check",
    "restore_check",
]
