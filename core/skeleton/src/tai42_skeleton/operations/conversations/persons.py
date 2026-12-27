"""Linked-person read doors.

Fetch a person row (identity, folded addresses, stored locale) and set or clear its
operator-declared locale override.
"""

from __future__ import annotations

import sys
from typing import Any

from pydantic import BaseModel, Field
from tai42_contract.conversations import Person
from tai42_contract.errors import UnavailableError
from tai42_contract.locale import InvalidLocaleError, normalize_optional_locale

from tai42_skeleton.operations import BadRequestError, NotFoundError, operation
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.response_models.conversations import PersonLocaleSetResult

from .backend import _require_backend
from .record_reach import person_in_reach

# The ``operations.conversations`` package instance THIS submodule belongs to, captured from
# ``sys.modules`` at import. A registry reload pops and re-imports the whole package, so each
# generation's submodules bind to their OWN package object here — a stale-but-orphaned handler
# then still reads (and a test still patches) the same generation it was built with. This is the
# package-alias test-double seam for ``get_conversations_manager``/``resolve_caller``/
# ``assert_runs_as_bindable``.
_pkg = sys.modules["tai42_skeleton.operations.conversations"]


class PersonLocaleRequest(BaseModel):
    """A person's stored ``locale``."""

    locale: str | None = Field(default=None, description="A BCP 47 tag; `null` clears the stored locale.")


@operation(
    summary="Read a conversation person",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    response_model=Person,
)
async def get_conversation_person(person_id: str) -> dict[str, Any]:
    """The person row named by ``person_id`` — its identity, folded addresses and stored ``locale``.

    ``locale`` is the person's stored BCP 47 tag, or ``null`` when none is known; the language a
    conversation's run stated is tried before it, the message's own hint after it. The subject read that serves a
    person's locale. The person is read by the readers of its routes, each reading the addresses on the routes it
    reads, an address's ``routes`` cut to those. A blank ``person_id`` is a 400; an unknown one, or one none of whose
    routes the caller reads, the one 404; no backend a loud 501.
    """
    if not person_id.strip():
        raise BadRequestError("person_id must be a non-blank person identifier")
    manager = _require_backend()
    person = await manager.persons.get_by_id(person_id)
    read = None if person is None else await person_in_reach(manager, person)
    if read is None:
        raise NotFoundError(f"conversation person not found: {person_id!r}")
    return read.model_dump(mode="json")


@operation(
    summary="Set a conversation person's locale",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, UnavailableError],
    response_model=PersonLocaleSetResult,
)
async def set_conversation_person_locale(person_id: str, locale: str | None) -> dict[str, Any]:
    """Set (or clear) a person's stored ``locale``.

    The language an operator set for the person, replacing the channel-seeded value. A
    conversation of the person tries it after the language its run last stated, before the message's own
    hint and the route's ``locale``. ``locale`` is a BCP 47 tag (canonicalized here — ``he-il`` stores as
    ``he-IL``); ``null`` clears it back to no-locale-known. A blank ``person_id`` or a malformed
    ``locale`` is a 400; an unknown person a 404; a person being erased a 503 with nothing changed; no backend
    a loud 501. Returns ``{"person_id", "locale"}``, the locale the person now holds.
    """
    if not person_id.strip():
        raise BadRequestError("person_id must be a non-blank person identifier")
    try:
        canonical = normalize_optional_locale(locale)
    except InvalidLocaleError as exc:
        raise BadRequestError(str(exc)) from exc
    person = await _require_backend().persons.set_locale(person_id, canonical)
    if person is None:
        raise NotFoundError(f"conversation person not found: {person_id!r}")
    return {"person_id": person.person_id, "locale": person.locale}
