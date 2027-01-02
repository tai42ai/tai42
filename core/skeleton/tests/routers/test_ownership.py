"""The ownership routes: each view hands its operation the query, each act addresses a record by the key its
kind's own routes address it by."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.access_control.models import AccessPolicy
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.routers.ownership as router
from tai42_skeleton.app.route_registry.scan import load_api_routes
from tai42_skeleton.operations import my_things
from tai42_skeleton.operations import team_things as ops
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.ownership.owed_completion import FormerOwnerNotToldError
from tai42_skeleton.ownership.team_thing_transfer import TransferredThing
from tai42_skeleton.ownership.team_things import TeamThingCursor, TeamThingPage

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.team_kinds import ADMIN, GADGETS, MAKER, Gadget, TeamKindStore, installed_team_kinds

_NESTED = "docs/report.pdf"


@pytest.fixture
def gadgets(monkeypatch: pytest.MonkeyPatch) -> Iterator[TeamKindStore]:
    async def _admin() -> Caller:
        return Caller(caller_id=ADMIN, policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    monkeypatch.setattr(ops, "resolve_caller", _admin)
    stores = installed_team_kinds(monkeypatch)
    stores["gadgets"].records[_NESTED] = Gadget(owner=MAKER, enabled=False)
    set_ownership_gate(monkeypatch, enable=True)
    with bound_caller_identity(ADMIN, is_admin=True):
        yield stores["gadgets"]
    reset_all_settings()


def _client() -> TestClient:
    routes = [
        Route(operation_metadata_of(op).route_template or "", handler, methods=["POST"])
        for op, handler in (
            (ops.transfer_team_thing, router.transfer_team_thing),
            (ops.disable_team_thing, router.disable_team_thing),
            (ops.enable_team_thing, router.enable_team_thing),
        )
    ]
    return TestClient(Starlette(routes=routes))


def test_each_act_route_reaches_a_record_whose_name_holds_a_slash(
    gadgets: TeamKindStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    transferred: list[tuple[str, str]] = []

    async def transfer(caller: str, kind: str, name: str, to: str | None) -> TransferredThing:
        transferred.append((kind, name))
        return TransferredThing(
            name=name, kind=kind, owner=caller, enabled=False, transferred_by=caller, transferred_at=datetime.now(UTC)
        )

    monkeypatch.setattr(ops, "_transfer_team_thing", transfer)
    client = _client()

    for act, body in (("transfer", {}), ("disable", None), ("enable", None)):
        answer = client.post(f"/api/ownership/team-things/gadgets/{_NESTED}/{act}", json=body)
        assert answer.status_code == 200, (act, answer.text)

    assert transferred == [("gadgets", _NESTED)]
    assert gadgets.writes == [(_NESTED, True)]
    assert gadgets.locked == [_NESTED, _NESTED]


def test_a_transfer_whose_former_owner_is_not_told_answers_a_503_marked_as_owing_its_completion(
    gadgets: TeamKindStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def landed_untold(caller: str, kind: str, name: str, to: str | None) -> TransferredThing:
        raise FormerOwnerNotToldError(GADGETS, name, caller, ConnectionError("feed store down"))

    monkeypatch.setattr(ops, "_transfer_team_thing", landed_untold)

    answer = _client().post(f"/api/ownership/team-things/gadgets/{_NESTED}/transfer", json={})

    assert answer.status_code == 503, answer.text
    assert answer.json() == {
        "error": f"gadget {_NESTED} is {ADMIN}'s now; its former owner is not yet told: feed store down",
        "completion_owed": True,
    }


def _view_client() -> TestClient:
    path = operation_metadata_of(ops.list_team_things).route_template or ""
    return TestClient(Starlette(routes=[Route(path, router.list_team_things, methods=["GET"])]))


def test_the_view_route_hands_every_owner_the_kind_and_the_cursor_to_the_operation(
    gadgets: TeamKindStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, Any]] = []

    async def list_team_things(caller: str, **kwargs: Any) -> TeamThingPage:
        asked.append(kwargs)
        return TeamThingPage(items=[], next=None)

    monkeypatch.setattr(ops._team_things, "list_team_things", list_team_things)

    answer = _view_client().get(
        "/api/ownership/team-things?owner=usr-a&owner=usr-b&kind=gadgets&after_kind=gadgets&after_name=a"
    )

    assert answer.status_code == 200, answer.text
    assert asked == [
        {"owners": ["usr-a", "usr-b"], "kind": "gadgets", "after": TeamThingCursor(kind="gadgets", name="a")}
    ]


@pytest.mark.parametrize("query", ["owners=usr-a", "kind=gadgets&kind=presets"])
def test_a_view_query_the_query_model_refuses_is_a_422(gadgets: TeamKindStore, query: str) -> None:
    answer = _view_client().get(f"/api/ownership/team-things?{query}")

    assert answer.status_code == 422, answer.text
    assert answer.json()["error"] == "invalid query parameters"


def _my_things_client() -> TestClient:
    path = operation_metadata_of(my_things.list_my_things).route_template or ""
    return TestClient(Starlette(routes=[Route(path, router.list_my_things, methods=["GET"])]))


def test_the_caller_s_own_things_are_served_under_the_kind_and_after_the_cursor_asked(gadgets: TeamKindStore) -> None:
    answer = _my_things_client().get(
        "/api/ownership/my-things?kind=gadgets&after_kind=gadgets&after_name=g-own-disabled"
    )

    assert answer.status_code == 200, answer.text
    data = answer.json()["data"]
    assert [item["name"] for item in data["items"]] == ["g-own-enabled"]
    assert data["next"] is None


@pytest.mark.parametrize(("query", "status"), [("owner=usr-a", 422), ("kind=gizmos", 400), ("after_name=a", 400)])
def test_a_my_things_query_it_cannot_serve_is_refused(gadgets: TeamKindStore, query: str, status: int) -> None:
    assert _my_things_client().get(f"/api/ownership/my-things?{query}").status_code == status


def test_every_signed_in_principal_reads_its_own_things() -> None:
    route = next(meta for meta in load_api_routes() if meta.path == "/api/ownership/my-things")

    assert (route.action, tuple(route.tags), route.self_service) == ("read", ("ownership",), True)
