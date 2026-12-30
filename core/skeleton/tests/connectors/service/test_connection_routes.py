"""The connection routes over the real service and store: what a person's request answers and what stands after it."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from tai42_contract.connectors.models import ConnectAskOutcome
from tai42_contract.connectors.providers import ConfigFieldSpec
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.operations.connections as conn_ops
import tai42_skeleton.routers.connections as router
from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.operations import connection_views

from ..._fakes.caller_identity import caller_identity, executing_as
from ..._fakes.ownership_check import set_ownership_gate
from ..._http_responses import response_data, response_json
from ...routers._json_body_stand_in import json_body_stand_in
from ..conftest import (
    CID,
    CID2,
    OWNER,
    form_way,
    install,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_record,
)
from .conftest import ORIGIN, install_in_place, recording_order, two_way_descriptor, without_its_sign_in


@pytest.fixture
def held(harness, http_edge, monkeypatch) -> Iterator[SimpleNamespace]:
    """The connections the store holds, and the store, behind the routes."""
    _, records, store, *_ = harness
    monkeypatch.setattr(router, "compute_deployment_origin", lambda request: ORIGIN)
    yield SimpleNamespace(records=records, store=store)
    reset_all_settings()


def _set_key(monkeypatch: pytest.MonkeyPatch, setting: str, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(setting)
    else:
        monkeypatch.setenv(setting, value)
    reset_all_settings()


@pytest.mark.parametrize("value", [None, "not-a-key"], ids=["missing", "malformed"])
@pytest.mark.parametrize(
    ("setting", "code", "body"),
    [
        (
            "CONNECTORS_KEK",
            "connectors-kek-misconfigured",
            {"connector_id": "widgets", "way": "key", "fields": {"api_key": "k"}},
        ),
        (
            "CONNECTORS_STATE_HMAC_KEY",
            "connectors-state-key-misconfigured",
            {"connector_id": "acme", "way": "signin"},
        ),
    ],
    ids=["sealing", "signing"],
)
async def test_a_connect_whose_key_is_not_usable_answers_a_refusal_naming_its_setting(
    held, monkeypatch, setting: str, code: str, body: dict, value: str | None
) -> None:
    _set_key(monkeypatch, setting, value)
    response = await router.start_connect(json_body_stand_in(body))
    answered = response_json(response)
    assert (response.status_code, answered["code"]) == (501, code)
    assert setting in answered["error"]
    assert "not-a-key" not in answered["error"]
    assert dict(held.records) == {}


async def test_a_connection_whose_secret_no_key_opens_is_disconnected_and_the_service_connected_again(
    held, monkeypatch
) -> None:
    recording_order(monkeypatch, held.store)
    held.records[CID] = make_form_record()
    _break_the_secret(held)
    ended = await router.disconnect(json_body_stand_in(connection_id=CID))
    assert response_data(ended) == {"connection_id": CID, "vendor_revocation": "skipped", "vendor_status": None}
    again = await router.start_connect(
        json_body_stand_in({"connector_id": "widgets", "way": "key", "fields": {"api_key": "k"}})
    )
    assert response_data(again)["state"] == "connected"
    assert list(held.records) == [response_data(again)["connection_id"]]


async def test_a_sign_in_connection_whose_secret_no_key_opens_is_disconnected_its_grant_told_as_not_revoked(
    held, monkeypatch
) -> None:
    order = recording_order(monkeypatch, held.store)
    held.records[CID] = make_oauth_record()
    _break_the_secret(held)
    ended = await router.disconnect(json_body_stand_in(connection_id=CID))
    assert response_data(ended) == {"connection_id": CID, "vendor_revocation": "failed", "vendor_status": None}
    assert order == [("delete", CID)]


async def _completed_once_the_way_is_gone(started) -> tuple[int, dict]:
    """The completion door's answer to ``started``'s redirect, its connector's ``oauth`` way gone meanwhile."""
    (signed,) = parse_qs(urlparse(response_data(started)["authorize_url"]).query)["state"]
    install_in_place(without_its_sign_in())
    answered = await router.oauth_complete(json_body_stand_in({"state": signed, "code": "c"}))
    return answered.status_code, response_data(answered)


_WAY_GONE = (400, {"kind": "failed", "reason": "connector acme has no oauth way"})


async def test_a_connect_completed_once_its_connector_has_no_sign_in_is_answered_as_failed(held) -> None:
    install_in_place(two_way_descriptor())
    started = await router.start_connect(json_body_stand_in({"connector_id": "acme", "way": "signin"}))
    assert await _completed_once_the_way_is_gone(started) == _WAY_GONE
    assert dict(held.records) == {}


async def test_a_reconnect_completed_once_its_connector_has_no_sign_in_is_answered_as_failed(held) -> None:
    install_in_place(two_way_descriptor())
    held.records[CID] = before = make_oauth_record()
    started = await router.reconnect(json_body_stand_in({}, connection_id=CID))
    assert await _completed_once_the_way_is_gone(started) == _WAY_GONE
    assert dict(held.records) == {CID: before}


# -- the reads ----------------------------------------------------------------


async def test_a_way_that_names_a_setting_is_taken_only_while_the_deployment_sets_it(held, monkeypatch) -> None:
    descriptor = two_way_descriptor()
    ways = [way.model_copy(update={"setting": "ACME_TOKENS"}) if way.id == "token" else way for way in descriptor.ways]
    install_in_place(descriptor.model_copy(update={"ways": ways}))

    async def _connect():
        return await router.start_connect(
            json_body_stand_in({"connector_id": "acme", "way": "token", "fields": {"token": "t"}})
        )

    monkeypatch.delenv("ACME_TOKENS", raising=False)
    assert (await _connect()).status_code == 400
    monkeypatch.setenv("ACME_TOKENS", "on")
    assert (await _connect()).status_code == 200


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Access control on over two named principals whose roles read connections; a request acts as the one bound.

    ``names`` holds the principals' rows, and ``reads`` the reads made of them.
    """
    names = {OWNER: "Alice", BOB: "Bob"}
    reads: list[str] = []

    async def _one(user_id: str) -> dict[str, str] | None:
        reads.append(user_id)
        return {"user_id": user_id, "display_name": names[user_id]} if user_id in names else None

    async def _all() -> list[dict[str, str]]:
        reads.append("every principal")
        return [{"user_id": user_id, "display_name": name} for user_id, name in names.items()]

    rows = SimpleNamespace(get_principal=_one, list_principals=_all)

    async def _role_reads(tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags)

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr("tai42_skeleton.ownership.check.readable_feature_tags", _role_reads)
    monkeypatch.setattr(management, "access_control_settings", lambda: AccessControlSettings(enable=True))
    monkeypatch.setattr(management, "access_control_store", lambda: rows)
    return SimpleNamespace(names=names, reads=reads)


BOB = "user:bob"
_PLAIN_WAY = form_way(
    [
        ConfigFieldSpec(key="api_key", label="API Key", target="env", secret=True),
        ConfigFieldSpec(key="region", label="Region", target="env", required=False),
    ]
)


def _break_the_secret(held) -> None:
    blob = held.store.blobs[CID]
    held.store.blobs[CID] = blob[:-1] + bytes([blob[-1] ^ 1])


def _install_a_plain_field() -> None:
    install(make_form_stdio_descriptor().model_copy(update={"ways": [_PLAIN_WAY]}))


async def _listed(as_principal: str) -> dict:
    with executing_as(caller_identity(as_principal)):
        return response_data(await router.connections(json_body_stand_in()))


async def _read(connection_id: str, as_principal: str):
    with executing_as(caller_identity(as_principal)):
        return await router.connection(json_body_stand_in(connection_id=connection_id))


async def test_a_listed_connection_names_its_owner_and_shows_its_plain_values_to_the_owner_alone(held, people) -> None:
    _install_a_plain_field()
    held.records[CID] = make_form_record(visibility="shared", config_values={"api_key": "SENTINEL", "region": "eu"})
    (own,) = (await _listed(OWNER))["items"]
    assert (own["owner_display_name"], own["values"], own["unavailable"]) == ("Alice", {"region": "eu"}, None)
    (shared,) = (await _listed(BOB))["items"]
    assert (shared["owner_display_name"], shared["values"], shared["shared_with"]) == ("Alice", None, "*")
    assert "SENTINEL" not in f"{own}{shared}"


async def test_a_list_names_its_owners_in_one_read(held, people) -> None:
    held.records[CID] = make_form_record(visibility="shared")
    held.records[CID2] = make_oauth_record(connection_id=CID2, visibility="shared", owner=BOB)
    names = [item["owner_display_name"] for item in (await _listed(OWNER))["items"]]
    assert (sorted(names), people.reads) == (["Alice", "Bob"], ["every principal"])


async def test_one_connection_names_its_owner_by_that_owners_row_alone(held, people) -> None:
    held.records[CID] = make_form_record()
    read = response_data(await _read(CID, OWNER))
    assert (read["owner_display_name"], people.reads) == ("Alice", [OWNER])
    people.reads.clear()
    with executing_as(caller_identity(OWNER)):
        opened = await connection_views.record_view(make_form_record())
    assert (opened.owner_display_name, people.reads) == ("Alice", [OWNER])


async def test_a_connection_whose_owner_has_no_row_goes_by_the_owners_id(held, people) -> None:
    held.records[CID] = make_form_record()
    del people.names[OWNER]
    assert response_data(await _read(CID, OWNER))["owner_display_name"] == OWNER


async def test_a_connection_whose_secret_no_key_opens_is_listed_with_no_value(held, people) -> None:
    _install_a_plain_field()
    held.records[CID] = make_form_record(config_values={"api_key": "k", "region": "eu"})
    _break_the_secret(held)
    (listed,) = (await _listed(OWNER))["items"]
    assert (listed["connection_id"], listed["values"]) == (CID, {})


async def test_a_list_opens_no_secret_where_no_way_has_a_plain_field(held, people, monkeypatch) -> None:
    def _opened(connection):
        raise AssertionError("a list reads the facts")

    held.records[CID] = make_form_record()
    held.records[CID2] = make_oauth_record(connection_id=CID2)
    monkeypatch.setattr(connection_views, "open_record_or_none", _opened)
    assert [item["values"] for item in (await _listed(OWNER))["items"]] == [{}, {}]


async def test_a_connection_of_a_connector_the_caller_may_not_use_is_told_unavailable_and_counted_unhealthy(
    held, people
) -> None:
    held.records[CID] = make_form_record()
    registry.reset_registry()
    listing = await _listed(OWNER)
    (own,) = listing["items"]
    refusal = "connector widgets is not yours or does not exist"
    assert (own["state"], own["unavailable"], listing["unhealthy"]) == ("connected", refusal, 1)
    assert response_data(await _read(CID, OWNER))["unavailable"] == refusal


async def test_anothers_shared_connection_of_a_connector_out_of_reach_is_not_the_callers_to_read(held, people) -> None:
    held.records[CID] = make_form_record(visibility="shared")
    assert [item["connection_id"] for item in (await _listed(BOB))["items"]] == [CID]
    registry.reset_registry()
    assert (await _listed(BOB))["items"] == []
    assert (await _read(CID, BOB)).status_code == 404


# -- the acts -----------------------------------------------------------------


async def test_a_share_that_replaces_the_deployments_connection_names_it(held, people, monkeypatch) -> None:
    async def _name(user_id: str) -> str:
        return user_id

    monkeypatch.setattr(
        "tai42_skeleton.connectors.service.connection_service.replacement.principal_display_name", _name
    )
    set_ownership_gate(monkeypatch, enable=False)
    held.records[CID] = make_form_record(visibility="shared", owner=BOB)
    held.records[CID2] = make_form_record(connection_id=CID2)
    shared = await router.share_connection(json_body_stand_in({"with": "*"}, connection_id=CID2))
    assert response_data(shared) == {
        "name": CID2,
        "visibility": "shared",
        "shared_with": "*",
        "replaced_connection_id": CID,
    }
    again = await router.share_connection(json_body_stand_in({"with": "*"}, connection_id=CID2))
    assert response_data(again)["replaced_connection_id"] is None
    unshared = await router.unshare_connection(json_body_stand_in(connection_id=CID2))
    assert response_data(unshared) == {"name": CID2, "visibility": "private", "shared_with": None}


async def test_a_confirm_completes_the_ask_over_the_stored_connection_for_its_owner_alone(
    held, people, monkeypatch
) -> None:
    confirmed: list[tuple[str, str, str]] = []

    async def _confirm(record, ask_id):
        confirmed.append((record.connection_id, record.config_values["api_key"].get_secret_value(), ask_id))
        return ConnectAskOutcome(ask=ask_id)

    monkeypatch.setattr(conn_ops, "confirm_connect_ask", _confirm)
    held.records[CID] = make_form_record()
    with executing_as(caller_identity(BOB)):
        refused = await router.confirm_ask(json_body_stand_in({"ask": "a1"}, connection_id=CID))
    assert (refused.status_code, confirmed) == (404, [])
    with executing_as(caller_identity(OWNER)):
        answered = await router.confirm_ask(json_body_stand_in({"ask": "a1"}, connection_id=CID))
    body = response_data(answered)
    assert (body["connection_id"], body["ask"], confirmed) == (CID, "a1", [(CID, "k", "a1")])
    assert not {"ask_held", "ask_confirm", "ask_closed"} & set(body)


async def test_a_list_tools_lists_as_the_caller_and_answers_the_connection(held, people, monkeypatch) -> None:
    asked: list[tuple[str, str]] = []

    async def _list(connection_id: str, principal: str) -> None:
        asked.append((connection_id, principal))

    held.records[CID] = make_form_record(visibility="shared")
    monkeypatch.setattr(router.connection_service, "list_tools_again", _list)
    with executing_as(caller_identity(BOB)):
        answered = await router.list_connection_tools(json_body_stand_in(connection_id=CID))
    assert (response_data(answered)["connection_id"], asked) == (CID, [(CID, BOB)])


async def test_a_list_tools_of_anothers_private_connection_is_refused_in_the_resolvers_words(held, people) -> None:
    held.records[CID] = make_form_record()
    with executing_as(caller_identity(BOB)):
        refused = await router.list_connection_tools(json_body_stand_in(connection_id=CID))
    assert (refused.status_code, response_json(refused)["error"]) == (400, f"connection {CID} is not yours")


async def test_a_list_tools_no_principal_acts_for_is_a_failure(held, people) -> None:
    held.records[CID] = make_form_record()
    refused = await router.list_connection_tools(json_body_stand_in(connection_id=CID))
    assert refused.status_code == 500
