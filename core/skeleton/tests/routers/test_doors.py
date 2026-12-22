"""``GET /api/doors`` and the ``list_doors`` operation: every declaration the serving generation holds, by name."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import declared_doors
from tests._held_door import held_door

from tai42_skeleton.operations.doors import list_doors as list_doors_operation
from tai42_skeleton.routers import doors as router

from .._http_requests import http_request
from .._http_responses import response_json

_PROBE_LISTED_DOOR = DoorDeclaration(
    name="probe:listed",
    identity="record",
    thread="session",
    may_start=("tool-run",),
    studio_page="conversations",
    owner="probe.owner",
)


@pytest.fixture(autouse=True)
def _probe_door() -> Iterator[None]:
    """A declaration held in the committed generation for the test alone."""
    with held_door(_PROBE_LISTED_DOOR):
        yield


def _expected() -> list[dict[str, object]]:
    return [declaration.model_dump(mode="json") for declaration in declared_doors()]


async def test_the_operation_lists_every_declaration_whole_by_name() -> None:
    listing = await list_doors_operation()
    doors = listing["doors"]
    assert doors == _expected()
    assert [door["name"] for door in doors] == sorted(door["name"] for door in doors)
    assert _PROBE_LISTED_DOOR.model_dump(mode="json") in doors


async def test_the_route_serves_the_listing_in_its_envelope() -> None:
    response = await router.list_doors(http_request("GET", "/api/doors"))
    assert response.status_code == 200
    assert response_json(response) == {"data": {"doors": _expected()}}
