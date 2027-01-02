"""An administrator's acts on a person whose id holds slashes, over the served app with access control on.

The id is sent as one percent-encoded segment, as every client of these doors sends it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import pytest

from tai42_skeleton.access_control.role_surface import seed_default_roles
from tai42_skeleton.app.ownership_facet import OwnershipFacet
from tai42_skeleton.versioning import store as versioning_module

from .._deployment_settings import turn_default_database_on
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.person_limits import MemoryPersonLimits, install_person_limits
from ._served_app import ADMIN_KEY, VIEWER_KEY, Served, bearer, raw_request, served, served_process

pytestmark = pytest.mark.usefixtures(served_process.__name__)

_PERSON = "idp:https://issuer.example/:sub"
_PRINCIPALS = "/api/auth/principals"
_PRINCIPAL = f"{_PRINCIPALS}/{quote(_PERSON, safe='')}"
_LIMITS = f"/api/limits/{quote(_PERSON, safe='')}"
_ADDED = {"user_id": _PERSON, "kind": "human", "display_name": "Alice", "role": "editor"}

_ACTS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", f"{_PRINCIPAL}/end", None),
    ("PUT", _PRINCIPAL, {"disabled": True}),
    ("PUT", _PRINCIPAL, {"display_name": "Bob"}),
    ("GET", _LIMITS, None),
    ("PUT", _LIMITS, {"max_agents": 3}),
    ("DELETE", _PRINCIPAL, None),
]


@pytest.fixture
async def server(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Served]:
    """The served app holding the principals and limits doors, the default roles seeded and no owned kind held."""
    turn_default_database_on(monkeypatch)
    versions = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: versions)
    install_person_limits(monkeypatch, MemoryPersonLimits())
    routers = ["tai42_skeleton.routers.principals", "tai42_skeleton.routers.limits"]
    async with served(monkeypatch, {"default_routers": "none", "routers_modules": routers}) as running:
        monkeypatch.setattr(OwnershipFacet, "registrations", lambda _facet: [])
        await seed_default_roles()
        yield running


async def _send(
    server: Served, method: str, target: str, body: dict[str, Any] | None = None, *, key: str | None = ADMIN_KEY
) -> tuple[int, Any]:
    """The door's status and JSON answer to ``method`` on ``target``, sent on the wire as given."""
    headers = {"Content-Type": "application/json", **(bearer(key) if key else {})}
    content = b"" if body is None else json.dumps(body).encode()
    status, _, answer = await raw_request(server.origin, method, target, body=content, headers=headers)
    return status, json.loads(answer)


async def _done(server: Served, method: str, target: str, body: dict[str, Any] | None = None) -> Any:
    """What the door answers the administrator, whose act it did."""
    status, answer = await _send(server, method, target, body)
    assert status == 200, answer
    return answer["data"]


async def _listed(server: Served) -> dict[str, Any] | None:
    """The person's row in the principals listing, ``None`` where it holds none."""
    rows = await _done(server, "GET", _PRINCIPALS)
    return next((row for row in rows if row["user_id"] == _PERSON), None)


async def test_an_administrator_manages_a_person_whose_id_holds_slashes(server: Served) -> None:
    assert (await _done(server, "POST", _PRINCIPALS, _ADDED))["user_id"] == _PERSON
    assert await _done(server, "GET", f"{_PRINCIPAL}/end") == {"owns": [], "used_by_others": []}

    for change in ({"disabled": True}, {"disabled": False}, {"display_name": "Bob"}):
        await _done(server, "PUT", _PRINCIPAL, change)
        row = await _listed(server)
        assert row is not None
        assert row | change == row

    written = await _done(server, "PUT", _LIMITS, {"max_agents": 3})
    assert (written["person"], written["override"]) == (_PERSON, {"max_agents": 3})
    assert await _done(server, "GET", _LIMITS) == written

    assert await _done(server, "DELETE", _PRINCIPAL) == {"user_id": _PERSON, "deleted": True}
    assert await _listed(server) is None


@pytest.mark.parametrize(("key", "refusal"), [(VIEWER_KEY, 403), (None, 401)], ids=["viewer", "no-credential"])
async def test_a_caller_without_the_right_is_refused_on_each_act(server: Served, key: str | None, refusal: int) -> None:
    await _done(server, "POST", _PRINCIPALS, _ADDED)
    before = await _listed(server)

    acts = [("POST", _PRINCIPALS, _ADDED | {"user_id": f"{_PERSON}-2"}), *_ACTS]
    statuses = [(await _send(server, *act, key=key))[0] for act in acts]

    assert statuses == [refusal] * len(acts)
    assert before is not None
    assert await _listed(server) == before
    assert (await _done(server, "GET", _LIMITS))["override"] == {}
