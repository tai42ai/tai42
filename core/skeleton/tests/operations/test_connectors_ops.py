"""Op-level oracles for the connector operations: each view by who asks, the names a connector is written by, the reads
a list makes, and the maker's acts."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, Field
from tai42_contract.connectors import types as contract_types
from tai42_contract.connectors.providers import ConfigFieldSpec
from tai42_contract.connectors.steps import ConnectionSteps
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.ownership import OwnedRecord, RecordDisabledError, RecordOutOfReachError
from tai42_contract.variables import Variable
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.connectors import connection_steps
from tai42_skeleton.connectors.custom import create as custom_create
from tai42_skeleton.connectors.custom import delete as custom_delete
from tai42_skeleton.connectors.custom import edit as custom_edit
from tai42_skeleton.connectors.custom import reach
from tai42_skeleton.connectors.custom.edit import EditedConnector
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.managed_listing import mounted_servers_of
from tai42_skeleton.connectors.oauth.discovery import ProtectedResource, ServerProbe, _ProtectedResourceDocument
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.operations import connector_views
from tai42_skeleton.operations import connectors as ops
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.variables.store import StoredVariable

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import every_role_reads_every_feature, set_ownership_gate
from ..connectors.conftest import (
    crypto_env as crypto_env,
)
from ..connectors.conftest import (
    form_way,
    installed,
    make_discovered_descriptor,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
)
from ..connectors.custom._records import AT, custom_record
from ..connectors.custom._saves import LISTED_BY_SAVE, discovered, listed_tools

RELAY = "relay_0a1b2c3d"
URL = "https://mcp.acme.test/mcp"
ISSUER = "https://id.acme.test"
SHARED = {"visibility": "shared", "shared_with": ["bob"]}
SIGN_IN = {
    "type": "mcp-url",
    "definition": {"url": URL},
    "credential": {
        "kind": "oauth",
        "issuer": ISSUER,
        "resource": URL,
        "scopes": ["read"],
        "registration_published": True,
        "client_document_accepted": False,
    },
}


class Stores:
    """What the stores hold; ``reads`` names each read made."""

    def __init__(self) -> None:
        self.records: list[CustomConnectorRecord] = []
        self.clients: dict[str, SimpleNamespace] = {}
        self.held: dict[str, dict[str, int]] = {}
        self.settings: list[MountedServerSettings] = []
        self.listings: list[KeptListing] = []
        self.variables: list[Variable] = []
        self.through: set[str] = set()
        self.reads: list[str] = []

    def hold(self, *records: CustomConnectorRecord) -> None:
        self.records = list(records)
        registry.hold_custom_connectors([custom_connector_entry(record) for record in records])

    async def list_records(self) -> list[CustomConnectorRecord]:
        self.reads.append("records")
        return self.records

    async def read_record(self, connector_id: str) -> CustomConnectorRecord | None:
        self.reads.append("record")
        return next((record for record in self.records if record.connector_id == connector_id), None)

    async def ownership(self) -> list[tuple[str, OwnedRecord]]:
        self.reads.append("ownership")
        return [(record.connector_id, record) for record in self.records]

    async def sources(self, connector_ids: Sequence[str]) -> dict[str, str]:
        self.reads.append("clients")
        return {each: "manual" for each in connector_ids if each in self.clients} | {
            each: "dynamic" for each in connector_ids if each not in self.clients
        }

    async def manual(self, connector_id: str) -> SimpleNamespace | None:
        return self.clients.get(connector_id)

    async def standing_counts(self, connector_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        self.reads.append("connections")
        return {each: self.held[each] for each in connector_ids if each in self.held}

    async def names(self) -> dict[str, str]:
        self.reads.append("names")
        return {"alice": "Alice A.", "bob": "Bob B."}

    async def categories(self) -> list[Any]:
        self.reads.append("categories")
        return [{"id": "other", "display_name": "Other", "sort_order": 9}]

    async def refusal(self) -> str | None:
        self.reads.append("offer")
        return "no sandbox here"

    async def read_settings(self, connector_id: str) -> list[MountedServerSettings]:
        return [each for each in self.settings if each.connector_id == connector_id]

    async def read_listings(self, connector_id: str) -> list[KeptListing]:
        return [each for each in self.listings if each.connector_id == connector_id]

    async def read_variables(self, names: Sequence[str]) -> dict[str, StoredVariable]:
        return {
            each.name: StoredVariable(record=each, sealed_value=None) for each in self.variables if each.name in names
        }

    async def held_by_things(self, _principal: str, connectors: Mapping[str, Any]) -> set[str]:
        return self.through & connectors.keys()


@pytest.fixture(autouse=True)
def stores(monkeypatch: pytest.MonkeyPatch, crypto_env: None) -> Iterator[Stores]:
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    reset_all_settings()
    every_role_reads_every_feature(monkeypatch)
    held = Stores()

    async def caller() -> SimpleNamespace:
        principal = connector_views.acting_principal()
        return SimpleNamespace(principal=principal, is_admin=principal == "root")

    monkeypatch.setattr(connector_views, "resolve_caller", caller)
    monkeypatch.setattr(connector_views, "list_custom_connectors", held.list_records)
    monkeypatch.setattr(connector_views, "read_custom_connector", held.read_record)
    monkeypatch.setattr(connector_views, "custom_connectors_ownership", held.ownership)
    monkeypatch.setattr(reach, "custom_connectors_ownership", held.ownership)
    monkeypatch.setattr(connector_views, "principal_display_names", held.names)
    monkeypatch.setattr(connector_views, "fetch_categories", held.categories)
    monkeypatch.setattr(connector_views, "command_server_refusal", held.refusal)
    monkeypatch.setattr(connector_views, "read_mounted_settings", held.read_settings)
    monkeypatch.setattr(connector_views, "read_connector_listings", held.read_listings)
    monkeypatch.setattr(connector_views, "read_variables", held.read_variables)
    monkeypatch.setattr(connector_views, "RedisPgConnectorTokenStore", lambda: held)
    monkeypatch.setattr(connector_views.client_store, "active_client_store", lambda: held)
    monkeypatch.setattr(registry, "_connectors_through_things", held.held_by_things)
    with registry.registrations_fresh():
        yield held


async def _listed(principal: str) -> dict[str, dict[str, Any]]:
    with bound_caller_identity(principal, is_admin=principal == "root"):
        return {each["id"]: each for each in (await ops.list_connectors())["connectors"]}


async def _one(principal: str, connector: str) -> dict[str, Any]:
    with bound_caller_identity(principal, is_admin=principal == "root"):
        return await ops.get_connector(connector)


# -- the list ---------------------------------------------------------------------------------------


async def test_an_installed_connector_is_everyone_s_with_its_ways_and_servers(stores: Stores) -> None:
    registry.register_connector(installed(make_oauth_descriptor(), item="acme_item"))
    row = (await _listed("bob"))["acme"]
    assert (row["source"]["kind"], row["source"]["item"], row["name"]) == ("marketplace", "acme_item", "acme")
    way = row["ways"][0]
    assert (way["id"], way["kind"], way["issuer"], way["automatic_client"]) == (
        "signin",
        "oauth",
        "https://acme.test",
        "none",
    )
    assert [(each["id"], each["title"], each["launch"]) for each in row["sub_services"]] == [
        ("mail", "acme_mail", {"type": "http", "url": "https://acme.test/mcp/mail"}),
        ("cal", "acme_cal", {"type": "http", "url": "https://acme.test/mcp/cal"}),
    ]
    assert (row["client_credentials"], row["exclude_tools"], row["others_connected"]) == ("not set", None, None)


async def test_a_connector_s_view_carries_the_schema_of_what_a_connection_may_set(stores: Stores) -> None:
    class Own(BaseModel):
        max_items: int | None = Field(default=None, description="The most items of a call.")

    registry.register_connector(installed(make_oauth_descriptor()))
    registry.register_connector(installed(make_form_stdio_descriptor(), item="widgets_item"))
    with connection_steps.registrations_fresh():
        connection_steps.register_connection_steps("acme", ConnectionSteps(connection_settings=Own))
        listed = await _listed("bob")
        one = await _one("bob", "acme")
    schema = listed["acme"]["connection_settings_schema"]
    assert schema["properties"]["max_items"]["description"] == "The most items of a call."
    assert one["connection_settings_schema"] == schema
    assert listed["widgets"]["connection_settings_schema"] is None


async def test_a_sign_in_found_by_discovery_alone_names_no_service(stores: Stores) -> None:
    registry.register_connector(installed(make_discovered_descriptor()))
    way = (await _listed("bob"))["remote"]["ways"][0]
    assert (way["issuer"], way["automatic_client"]) == (None, None)


async def test_a_way_that_names_a_setting_is_shown_only_while_the_deployment_sets_it(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    oauth = make_oauth_descriptor()
    token = form_way([ConfigFieldSpec(key="token", label="Token", target="header")], way_id="token")
    ways = [*oauth.ways, token.model_copy(update={"setting": "ACME_TOKENS"})]
    registry.register_connector(installed(oauth.model_copy(update={"ways": ways})))
    monkeypatch.delenv("ACME_TOKENS", raising=False)
    assert [way["id"] for way in (await _listed("bob"))["acme"]["ways"]] == ["signin"]
    monkeypatch.setenv("ACME_TOKENS", "on")
    assert [way["id"] for way in (await _listed("bob"))["acme"]["ways"]] == ["signin", "token"]


async def test_a_connector_without_a_sign_in_has_no_client_credentials(stores: Stores) -> None:
    registry.register_connector(installed(make_form_stdio_descriptor()))
    row = (await _listed("bob"))["widgets"]
    assert row["client_credentials"] is None
    assert all(each["launch"]["type"] == "stdio" and each["launch"]["url"] is None for each in row["sub_services"])


async def test_an_administrator_reads_how_many_others_connected_an_installed_one(stores: Stores) -> None:
    registry.register_connector(installed(make_oauth_descriptor()))
    stores.held = {"acme": {"root": 1, "alice": 2, "bob": 1}}
    stores.clients = {"acme": SimpleNamespace(client_id="app", auth_method="client_secret_post")}
    row = (await _listed("root"))["acme"]
    assert (row["others_connected"], row["client_credentials"]) == (3, "set")
    assert (await _listed("alice"))["acme"]["others_connected"] is None


async def test_the_maker_reads_what_a_sharee_does_not(stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    record = custom_record(**SHARED, session_ttl_seconds=3600)
    stores.hold(record)
    stores.held = {RELAY: {"alice": 1, "bob": 2}}
    settings = MountedServerSettings(connector_id=RELAY, sub_service="default", exclude=["drop"])
    servers = mounted_servers_of(custom_connector_entry(record), {(RELAY, "default"): settings}, {})
    monkeypatch.setattr(instance.app, "_mounted_servers", servers)

    mine, theirs = (await _listed("alice"))[RELAY], (await _listed("bob"))[RELAY]
    assert (mine["exclude_tools"], mine["others_connected"], mine["source"]["mine"]) == (["drop"], 2, True)
    assert (theirs["exclude_tools"], theirs["others_connected"], theirs["source"]["mine"]) == (None, None, False)
    assert theirs["source"] == {
        "kind": "custom",
        "type": "mcp-command",
        "owner": "alice",
        "owner_display_name": "Alice A.",
        "visibility": "shared",
        "shared_with": ["bob"],
        "enabled": True,
        "mine": False,
        "sandbox_profile": None,
        "runs_as": None,
        "session_ttl_seconds": 3600,
    }
    assert theirs["ways"][0]["fields"] == [
        {"key": "api_key", "name": "API_KEY", "label": "Key", "secret": True, "required": True, "prefix": ""}
    ]
    assert RELAY not in await _listed("carol")


async def test_a_custom_sign_in_names_its_service_and_its_client(stores: Stores) -> None:
    stores.hold(custom_record(**SIGN_IN))
    way = (await _listed("alice"))[RELAY]["ways"][0]
    assert (way["issuer"], way["automatic_client"]) == (ISSUER, "dynamic")


async def test_a_connectable_one_is_listed_with_what_connecting_it_takes_alone(stores: Stores) -> None:
    stores.hold(custom_record())
    stores.through = {RELAY}
    row = (await _listed("bob"))[RELAY]
    assert row.keys() == {
        "id",
        "name",
        "display_name",
        "description",
        "icon_url",
        "category",
        "source",
        "cardinality",
        "noun",
        "ways",
        "sub_services",
        "lines",
        "listing",
        "client_credentials",
        "connectable",
    }
    assert row["source"] == {"kind": "custom", "owner_display_name": "Alice A."}
    assert row["connectable"] is True
    assert "launch" not in row["sub_services"][0]
    assert "Alice A.'s MCP server" in row["lines"]["connect"]
    assert await _one("bob", RELAY) == row


async def test_the_list_is_by_display_name_with_the_types_and_the_callback_addresses(stores: Stores) -> None:
    stores.hold(
        custom_record(connector_id="b_1", name="b", display_name="beta"),
        custom_record(connector_id="a_1", name="a", display_name="Alpha"),
        custom_record(connector_id="c_1", name="c", display_name="Gamma"),
    )
    with bound_caller_identity("alice"):
        listed = await ops.list_connectors()
    assert [each["display_name"] for each in listed["connectors"]] == ["Alpha", "beta", "Gamma"]
    assert [each["id"] for each in listed["categories"]] == ["other"]
    reasons = {each["id"]: each["unavailable_reason"] for each in listed["types"]}
    assert (reasons["mcp-url"], reasons["mcp-command"]) == (None, "no sandbox here")
    assert "compile" not in listed["types"][0]
    assert all(
        uri.startswith(("https://app.example.com/", "http://localhost:5173/")) for uri in listed["redirect_uris"]
    )


@pytest.mark.parametrize("count", [1, 50])
async def test_a_list_reads_each_store_once_whatever_it_holds(stores: Stores, count: int) -> None:
    stores.hold(*(custom_record(connector_id=f"r_{n}", name=f"r{n}", **SIGN_IN) for n in range(count)))
    assert len(await _listed("alice")) == count
    assert sorted(stores.reads) == ["categories", "clients", "connections", "names", "offer", "records"]


async def test_with_no_store_the_installed_ones_alone_are_listed(
    monkeypatch: pytest.MonkeyPatch, stores: Stores
) -> None:
    registry.register_connector(installed(make_oauth_descriptor()))
    monkeypatch.setattr(connector_views, "component_store_configured", lambda _component: False)
    with bound_caller_identity("root", is_admin=True):
        listed = await ops.list_connectors()
    assert [(each["id"], each["client_credentials"], each["others_connected"]) for each in listed["connectors"]] == [
        ("acme", "not set", 0)
    ]
    assert listed["categories"] == []
    assert not {"clients", "connections", "categories"} & set(stores.reads)
    assert (await _one("bob", "acme"))["tools"] == []


# -- one connector ----------------------------------------------------------------------------------


async def test_one_connector_tells_its_tools_as_they_are_offered(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores.hold(custom_record())
    stores.settings = [MountedServerSettings(connector_id=RELAY, sub_service="default", exclude=["drop"])]
    title = next(iter(mounted_servers_of(custom_connector_entry(custom_record()), {}, {})))
    tools = listed_tools("send", "Read-All", "drop")
    stores.listings = [KeptListing(title=title, connector_id=RELAY, tools=tools, listed_at=AT)]
    monkeypatch.setattr(instance.app, "_mcp_skipped_tools", {title: {"relay__send": "unusable_schema"}})
    view = await _one("alice", "relay")
    assert [(each["name"], each["served_name"], each["offered"], each["skipped"]) for each in view["tools"]] == [
        ("send", "relay__send", True, "unusable_schema"),
        ("Read-All", "relay__read_all", True, None),
        ("drop", "relay__drop", False, None),
    ]
    assert view["exclude_tools"] == ["drop"]
    assert view["definition"] == custom_record().definition
    assert view["credential"]["fields"][0]["name"] == "API_KEY"
    assert view["credential"]["client"] is None


async def test_a_stored_client_is_told_without_its_secret(stores: Stores) -> None:
    stores.hold(custom_record(**SIGN_IN))
    stores.clients = {
        RELAY: SimpleNamespace(client_id="own", auth_method="client_secret_basic", client_secret="s3cret")
    }
    view = await _one("alice", RELAY)
    assert view["credential"]["client"] == {"client_id": "own", "token_endpoint_auth_method": "client_secret_basic"}
    assert (view["credential"]["issuer"], view["client_credentials"]) == (ISSUER, "set")


async def test_the_names_a_definition_holds_are_told_as_its_owner_reads_them(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(contract_types._CONNECTOR_TYPES, LISTED_BY_SAVE.id, LISTED_BY_SAVE)
    registry.register_connector(installed(make_oauth_descriptor()))
    definition = {"source": "one", "accounts": ["acme", "bobs_1", "gone_1"], "values": ["TOKEN", "HIDDEN"]}
    stores.hold(
        custom_record(type=LISTED_BY_SAVE.id, definition=definition, credential={"kind": "none"}, **SHARED),
        custom_record(
            connector_id="bobs_1", name="bobs", display_name="Bob's", owner="bob", visibility="shared", shared_with="*"
        ),
    )
    stores.variables = [
        Variable(name=name, owner=owner, value=None, secret=True, created_at=AT, updated_at=AT)
        for name, owner in (("TOKEN", "alice"), ("HIDDEN", "bob"))
    ]
    view = await _one("bob", RELAY)
    assert view["definition"] == {
        "source": "one",
        "accounts": [
            {"id": "acme", "display_name": registry.get_connector("acme").display_name, "owner_display_name": None},
            {"id": "bobs_1", "display_name": "Bob's", "owner_display_name": "Bob B."},
            {"id": "gone_1", "display_name": None, "owner_display_name": None},
        ],
        "values": [
            {"name": "TOKEN", "secret": True, "owner_display_name": "Alice A."},
            {"name": "HIDDEN", "secret": None, "owner_display_name": None},
        ],
    }


@pytest.mark.parametrize("written", [RELAY, "relay", "absent"])
async def test_a_connector_out_of_reach_is_refused_as_it_was_written(stores: Stores, written: str) -> None:
    stores.hold(custom_record())
    with pytest.raises(NotFoundError, match=f"^connector {written} is not yours or does not exist$"):
        await _one("carol", written)


async def test_a_disabled_connector_is_read_by_its_owner_and_refused_a_sharee(stores: Stores) -> None:
    stores.hold(custom_record(enabled=False, **SHARED))
    assert (await _one("alice", "relay"))["source"]["enabled"] is False
    with pytest.raises(RecordDisabledError, match=f"connector {RELAY} is disabled"):
        await _one("bob", "relay")


# -- the discovery ----------------------------------------------------------------------------------


def _answering(monkeypatch: pytest.MonkeyPatch, name: str | None, *, sign_in: bool) -> None:
    document = _ProtectedResourceDocument(resource=URL, authorization_servers=[ISSUER])
    resource = ProtectedResource(document=document, challenge_scopes=None) if sign_in else None
    monkeypatch.setattr(ops, "probe_or_refuse", AsyncMock(return_value=ServerProbe(name=name, resource=resource)))
    monkeypatch.setattr(ops, "discover_or_refuse", AsyncMock(return_value=discovered(ISSUER, URL)))


async def test_a_server_that_publishes_a_sign_in_is_told_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _answering(monkeypatch, "Relay server", sign_in=True)
    assert await ops.discover_connector(URL) == {
        "sign_in": {"issuer": ISSUER, "resource": URL, "scopes": ["read"], "automatic_client": "dynamic"},
        "name_hint": "Relay server",
    }


async def test_a_server_with_no_sign_in_and_no_name_is_called_by_its_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _answering(monkeypatch, None, sign_in=False)
    assert await ops.discover_connector(URL) == {"sign_in": None, "name_hint": "mcp.acme.test"}


@pytest.mark.parametrize("url", ["http://mcp.acme.test/mcp", "relay", ""])
async def test_an_address_that_is_no_server_s_is_refused_before_it_is_asked(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _answering(monkeypatch, None, sign_in=False)
    with pytest.raises(BadRequestError) as caught:
        await ops.discover_connector(url)
    assert caught.value.message == "url must be an https URL (http for a loopback host)"


# -- the maker's acts -------------------------------------------------------------------------------


async def test_a_create_answers_the_connector_s_view(stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    made = AsyncMock(return_value=custom_record(**SHARED))
    monkeypatch.setattr(custom_create, "create_connector", made)
    with bound_caller_identity("alice"):
        view = await ops.create_connector(
            name="relay",
            display_name="Relay",
            type="mcp-command",
            definition={"command": "uvx"},
            credential=contract_types.NoCredential(),
            session_ttl_seconds=3600,
            share_with=["bob"],
        )
    assert made.await_args is not None
    given = made.await_args.args[0]
    assert (given.name, given.share_with, given.category) == ("relay", ["bob"], "other")
    assert given.session_ttl_seconds == 3600
    assert (view["id"], view["others_connected"], view["source"]["shared_with"]) == (RELAY, 0, ["bob"])


async def test_an_edit_sends_the_fields_given_alone(stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    stores.hold(custom_record())
    edited = AsyncMock(return_value=EditedConnector(record=custom_record(display_name="New"), revoked_connections=2))
    monkeypatch.setattr(custom_edit, "edit_connector", edited)
    with bound_caller_identity("alice"):
        answer = await ops.edit_connector("relay", display_name="New", runs_as=None, session_ttl_seconds=None)
    assert edited.await_args is not None
    connector_id, given = edited.await_args.args
    assert connector_id == RELAY
    assert given.record_fields() == {"display_name": "New", "runs_as": None, "session_ttl_seconds": None}
    assert (answer["connector"]["display_name"], answer["revoked_connections"]) == ("New", 2)


async def test_a_delete_answers_how_many_connections_it_ended(stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    stores.hold(custom_record())
    deleted = AsyncMock(return_value=3)
    monkeypatch.setattr(custom_delete, "delete_connector", deleted)
    with bound_caller_identity("alice"):
        assert await ops.delete_connector("relay") == {"revoked_connections": 3}
    deleted.assert_awaited_once_with(RELAY)


@pytest.fixture
def shares(stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    """The share act over the held record, with access control off."""
    set_ownership_gate(monkeypatch, enable=False)

    async def stored(connector_id: str) -> CustomConnectorRecord:
        record = await stores.read_record(connector_id)
        if record is None:
            raise RecordOutOfReachError(contract_types.CUSTOM_CONNECTOR_KIND, connector_id)
        return record

    async def rewrite(_as_read: CustomConnectorRecord, record: CustomConnectorRecord) -> None:
        stores.hold(record)

    monkeypatch.setattr(ops, "stored_connector", stored)
    monkeypatch.setattr(ops, "rewrite_connector_ownership", rewrite)


@pytest.mark.usefixtures("shares")
async def test_a_share_and_an_unshare_answer_the_connector_s_view(stores: Stores) -> None:
    stores.hold(custom_record())
    shared = await ops.share_connector("relay", "*")
    assert (shared["id"], shared["source"]["visibility"], shared["source"]["shared_with"]) == (RELAY, "shared", "*")
    private = await ops.unshare_connector(RELAY)
    assert (private["source"]["visibility"], private["source"]["shared_with"]) == ("private", None)


async def test_every_write_is_refused_while_the_store_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tai42_skeleton.operations.connector_store_gate.component_store_configured", lambda _component: False
    )
    created = {"name": "relay", "display_name": "Relay", "type": "mcp-url", "definition": {"url": URL}}
    with bound_caller_identity("alice"):
        for write in (
            ops.discover_connector(URL),
            ops.create_connector(**created, credential=contract_types.NoCredential()),
            ops.edit_connector(RELAY, display_name="New"),
            ops.delete_connector(RELAY),
            ops.share_connector(RELAY, "*"),
            ops.unshare_connector(RELAY),
        ):
            with pytest.raises(NotSupportedError) as caught:
                await write
            assert caught.value.extra == {"code": "connectors-not-configured"}
