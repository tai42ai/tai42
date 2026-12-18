"""The linked-person doors: the person read and the locale write's answer.

A person aggregates addresses on several routes, so it is read by the readers of its routes,
each reading the addresses of the routes it reads; a caller who reads none of them meets the
unknown-person answer. The locale write answers the locale it wrote and nothing of a route.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.conversations import Person
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import NotFoundError

from .conftest import person_address
from .read_doors_harness import READ_ROUTE, reading_as, routed_record_redis, serve_read_routes

pytestmark = pytest.mark.usefixtures(routed_record_redis.__name__)

_PERSON_ID = "0b6c2a52-6f3e-4a8e-9d55-2f4f8e7c1a90"
_OPEN_ADDRESS = "+15550002222"
_SECRET_ADDRESS = "+15550003333"
#: A route the owner shares with ``bob``, and another route of the same owner shared with nobody.
_OPEN = READ_ROUTE.model_copy(update={"route_name": "open", "visibility": "shared", "shared_with": ["bob"]})
_SECRET = READ_ROUTE.model_copy(update={"route_name": "secret"})
_UNKNOWN_PERSON = rf"^conversation person not found: '{_PERSON_ID}'$"


@pytest.fixture(autouse=True)
def _person_on_open_and_secret(routed_record_redis, monkeypatch):
    """A person with one address on ``open`` and one on ``secret``, both routes served."""
    monkeypatch.setattr(persons_module, "client_ctx", client_ctx_yielding(routed_record_redis))
    serve_read_routes(monkeypatch, _OPEN, _SECRET)
    person = Person(
        person_id=_PERSON_ID,
        target_kind="agent",
        target_name="relay",
        created_at=datetime.now(UTC),
        addresses=[
            person_address(_OPEN_ADDRESS, routes=("open",)),
            person_address(_SECRET_ADDRESS, routes=("secret",)),
        ],
    )
    routed_record_redis.seed_person(person)


def _addresses(person: dict) -> list[tuple[str, list[str]]]:
    return [(address["address"], address["routes"]) for address in person["addresses"]]


async def test_a_sharee_reads_the_addresses_of_the_routes_it_reads(monkeypatch):
    with reading_as(monkeypatch, "bob"):
        person = await ops.get_conversation_person(_PERSON_ID)
    assert person["person_id"] == _PERSON_ID
    assert _addresses(person) == [(_OPEN_ADDRESS, ["open"])]


async def test_the_owner_of_every_route_reads_every_address(monkeypatch):
    with reading_as(monkeypatch, "svc"):
        person = await ops.get_conversation_person(_PERSON_ID)
    assert _addresses(person) == [(_OPEN_ADDRESS, ["open"]), (_SECRET_ADDRESS, ["secret"])]


async def test_a_route_cut_from_an_address_leaves_the_routes_the_caller_reads(routed_record_redis, monkeypatch):
    routed_record_redis.seed_person(
        Person(
            person_id=_PERSON_ID,
            target_kind="agent",
            target_name="relay",
            created_at=datetime.now(UTC),
            addresses=[person_address(_OPEN_ADDRESS, routes=("secret", "open"))],
        )
    )
    with reading_as(monkeypatch, "bob"):
        person = await ops.get_conversation_person(_PERSON_ID)
    assert _addresses(person) == [(_OPEN_ADDRESS, ["open"])]


@pytest.mark.parametrize(("principal", "is_admin"), [("carol", False), ("root", True)])
async def test_a_caller_who_reads_none_of_the_persons_routes_meets_the_unknown_person(monkeypatch, principal, is_admin):
    with reading_as(monkeypatch, principal, is_admin=is_admin):
        with pytest.raises(NotFoundError, match=_UNKNOWN_PERSON):
            await ops.get_conversation_person(_PERSON_ID)
        with pytest.raises(NotFoundError, match=r"^conversation person not found: 'nobody'$"):
            await ops.get_conversation_person("nobody")


async def test_a_sharee_of_a_disabled_route_meets_the_unknown_person(monkeypatch):
    serve_read_routes(monkeypatch, _OPEN.model_copy(update={"enabled": False}), _SECRET)
    with reading_as(monkeypatch, "bob"), pytest.raises(NotFoundError, match=_UNKNOWN_PERSON):
        await ops.get_conversation_person(_PERSON_ID)


async def test_the_locale_write_answers_the_locale_it_wrote(routed_record_redis, monkeypatch):
    with reading_as(monkeypatch, "bob"):
        answer = await ops.set_conversation_person_locale(_PERSON_ID, "he-il")
    assert answer == {"person_id": _PERSON_ID, "locale": "he-IL"}
    stored = routed_record_redis._strings[ConversationsSettings().keyspace.person_key(_PERSON_ID)]
    assert Person.model_validate_json(stored).locale == "he-IL"
