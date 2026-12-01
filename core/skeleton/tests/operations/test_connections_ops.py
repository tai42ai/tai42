"""Op-level oracles for the connection operations: the directory's ways and cardinality, the listing's
views with their way, the reads' 404s, the store-off refusal, and the service refusals' mapping."""

from __future__ import annotations

import pytest
from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.providers import ConfigFieldSpec
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, ServedRecord
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError, NotSupportedError
from tai42_skeleton.operations import connections as conn_ops

from ..connectors.conftest import (
    CID,
    CID2,
    form_way,
    installed,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)


@pytest.fixture(autouse=True)
def _installed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    reset_all_settings()

    async def _no_categories():
        return []

    monkeypatch.setattr(conn_ops, "fetch_categories", _no_categories)
    registry.reset_registry()
    oauth = make_oauth_descriptor()
    token = form_way([ConfigFieldSpec(key="api_key", label="Key", target="header", secret=True)], way_id="token")
    registry.register_connector(installed(oauth.model_copy(update={"ways": [*oauth.ways, token]})))
    registry.register_connector(installed(make_form_stdio_descriptor(), item="widgets_item", cardinality="many"))
    yield
    registry.reset_registry()


async def test_the_directory_reports_each_connector_s_ways_and_cardinality() -> None:
    directory = await conn_ops.list_connectors_directory()
    rows = {row["id"]: row for row in directory["connectors"]}
    assert rows["acme"]["cardinality"] == "one"
    assert [(way["id"], way["kind"]) for way in rows["acme"]["ways"]] == [("signin", "oauth"), ("token", "form")]
    assert [field["key"] for field in rows["acme"]["ways"][1]["fields"]] == ["api_key"]
    assert (rows["widgets"]["item"], rows["widgets"]["cardinality"]) == ("widgets_item", "many")


async def test_the_listing_answers_each_reached_record_with_its_way(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [
        ServedRecord(record=make_oauth_record(), single=True),
        ServedRecord(record=make_form_record(connection_id=CID2, visibility="shared"), single=False),
    ]

    async def _all():
        return records

    async def _permitting(keyed, act, *, feature):
        return keyed

    monkeypatch.setattr(conn_ops, "load_all_records", _all)
    monkeypatch.setattr(conn_ops, "records_permitting", _permitting)
    listing = await conn_ops.list_connections()
    assert [(item["connection_id"], item["way"], item["visibility"]) for item in listing["items"]] == [
        (CID, "signin", "private"),
        (CID2, "key", "shared"),
    ]
    assert "access_token" not in str(listing)


CID3 = "33333333-3333-4333-8333-333333333333"
CID4 = "44444444-4444-4444-8444-444444444444"
# The slot each record's row holds, as the store reads it beside the ciphertext: the private one its
# owner holds, the deployment's shared one, a replaced record written beside the one its owner holds,
# and a ``many`` connector's record, which the store never arbitrates.
_SERVED = [
    ServedRecord(record=make_oauth_record(connection_id=CID), single=True),
    ServedRecord(record=make_oauth_record(connection_id=CID2, owner="user:bob", visibility="shared"), single=True),
    ServedRecord(record=make_oauth_record(connection_id=CID3, state="revoked"), single=False),
    ServedRecord(record=make_form_record(connection_id=CID4), single=False),
]
_HOLDS_SLOT = {CID: True, CID2: True, CID3: False, CID4: None}


async def test_the_listing_serves_holds_slot_from_each_rows_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _all():
        return _SERVED

    async def _permitting(keyed, act, *, feature):
        return keyed

    monkeypatch.setattr(conn_ops, "load_all_records", _all)
    monkeypatch.setattr(conn_ops, "records_permitting", _permitting)
    listing = await conn_ops.list_connections()
    assert {item["connection_id"]: item["holds_slot"] for item in listing["items"]} == _HOLDS_SLOT


@pytest.mark.parametrize("served", _SERVED, ids=["held", "shared", "replaced", "many"])
async def test_the_record_read_serves_holds_slot_from_its_rows_slot(
    monkeypatch: pytest.MonkeyPatch, served: ServedRecord
) -> None:
    async def _one(cid):
        return served if cid == served.record.connection_id else None

    async def _reachable(record):
        return []

    async def _permitted(record, act, *, name, feature):
        return None

    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _one)
    monkeypatch.setattr(conn_ops, "_probe_unreachable", _reachable)
    monkeypatch.setattr(conn_ops, "check_act", _permitted)
    view = await conn_ops.get_connection(served.record.connection_id)
    assert view["holds_slot"] is _HOLDS_SLOT[served.record.connection_id]


async def test_a_record_of_a_connector_no_item_ships_holds_its_slot_only_where_its_row_says() -> None:
    gone = make_oauth_record(connector_id="departed")
    assert conn_ops.connection_view(gone, single=True).holds_slot is True
    assert conn_ops.connection_view(gone, single=False).holds_slot is None


@pytest.mark.parametrize("state", ["healthy", "nope"])
async def test_the_listing_refuses_a_state_that_is_not_one(state) -> None:
    with pytest.raises(BadRequestError):
        await conn_ops.list_connections(state=state)


async def test_a_missing_connection_is_a_404_on_every_read_and_act(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(cid):
        return None

    async def _not_found(cid, *, include_expired=False):
        raise ConnectionNotFoundError(cid)

    monkeypatch.setattr(conn_ops, "load_served_record_or_none", _none)
    # A disconnect loads its record with a lapsed session's included (it stays purgeable).
    monkeypatch.setattr(conn_ops, "load_record", _not_found)
    for call in (
        conn_ops.get_connection(CID),
        conn_ops.reconnect(CID, origin="https://app.example.com"),
        conn_ops.patch_sub_services(CID, ["mail"], origin="https://app.example.com"),
        conn_ops.disconnect(CID),
    ):
        with pytest.raises(NotFoundError):
            await call


async def test_a_connect_refuses_with_the_store_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD")
    reset_all_settings()
    with pytest.raises(NotSupportedError) as info:
        await conn_ops.start_connect("acme", origin="https://app.example.com")
    assert info.value.extra["code"] == "connectors-not-configured"


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (ValueError("connector acme declares 2 ways; name one in way: signin (Sign in), token (Key)"), BadRequestError),
        (ValueError("api_key is required"), BadRequestError),
        (ConnectionConflictError("you already have a connection for acme; reconnect or disconnect it"), ConflictError),
        (ConnectorClientRequiredError("acme"), NotSupportedError),
    ],
)
async def test_a_service_refusal_maps_to_its_status(raised, expected) -> None:
    async def _refuse():
        raise raised

    with pytest.raises(expected) as info:
        await conn_ops._service_call(_refuse())
    assert str(raised) in str(info.value)
    if isinstance(raised, ConnectorClientRequiredError):
        assert info.value.extra == {"code": "connector-client-credentials-required", "connector_id": "acme"}
