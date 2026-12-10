"""The per-kind save rules the versioned-document restore runs before it writes a document.

The versioned-document store is body-opaque and kind-agnostic, so a kind that has save rules
registers a checker opener here, keyed by its ``kind``. The restore opens the checker of each
kind it is about to write before it opens its own connection, runs it over the ACTIVE version
body of each document of that kind, and closes it after the import committed (or failed). A kind
with no registered opener restores unchecked.

The checker is opened around the import rather than called per document because a check may
have side effects that must outlive the import only if it committed: the preset kind's checker
is one binding save region, which admits each document's state binding (attaching its templates)
and detaches them if the import does not commit. A second kind that carries door bindings shares
that region (one opener for the binding kinds) rather than opening its own: two regions cannot
be held by one task, as the second would wait on the first's lock.

A registered check runs only the rules whose verdict depends on the document itself (its body,
and the stores the sections restored before it fill): the restore's import loop registers
nothing in the live process registries, so a rule judging the body against them would restore
the same document differently on a fresh and on a live deployment.

A check refuses a document by raising a ``ValueError`` or a binding refusal of the states store
(the restore skips that document and reports it); any other error is a store or transport
failure that fails the section.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

#: A restore check: called with the document row's ``name`` and its active version body.
RestoreChecker = Callable[[str, dict[str, Any]], Awaitable[None]]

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


__all__ = ["RestoreCheckOpener", "RestoreChecker", "register_restore_check", "restore_check_opener"]
