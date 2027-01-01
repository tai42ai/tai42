"""The owner's edit of a custom connector: what it asks before it writes, what still uses a tool holds it, and on a
real Postgres and Redis the whole edit lands in one transaction.

An integration test needs a live backend: set ``TAI42_SKELETON_REAL_PG=1``, point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres and ``CONNECTOR_STORE_REDIS_URL`` at a Redis. Selected without them, it fails.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import nullcontext
from typing import Any
from unittest.mock import AsyncMock

import pytest
from tai42_contract.connectors import types as contract_types
from tai42_contract.connectors.types import CustomConnectorRecord, OAuthCredential
from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetBody
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND
from tai42_contract.tools import ReferenceHolder
from tai42_kit.clients import client_ctx
from tai42_kit.clients.background_end import wait_for_background_ends
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.config.service.selection_holders import unpick_holders
from tai42_skeleton.connectors.command_server.server_save import ListedServer, SaveStepFailedError
from tai42_skeleton.connectors.custom import edit, ownership, save
from tai42_skeleton.connectors.custom.descriptor import SUB_SERVICE_ID
from tai42_skeleton.connectors.custom.edit import ConnectorEdit, edit_connector
from tai42_skeleton.connectors.custom.store import create_custom_connector, read_custom_connector
from tai42_skeleton.connectors.store.client_store import ConnectorClientStore
from tai42_skeleton.connectors.store.listing_store import KeptListing, keep_listing, read_connector_listings
from tai42_skeleton.connectors.store.mounted_settings_store import (
    MountedServerSettings,
    read_mounted_settings,
    write_mounted_settings,
)
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.holders import JudgedConfig
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.sandbox_profiles import pointer
from tai42_skeleton.tools import holder_kinds

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.owned_records import FixtureRecord, registered_records
from ..._fakes.ownership_check import every_role_reads_every_feature, set_ownership_gate
from ..._fakes.stored_settings import serve_stored_settings
from ._records import AT, custom_record
from ._saves import (
    LISTED_BY_SAVE,
    SEVERAL_ACCOUNTS,
    SaveRun,
    discovered,
    label_tool,
    listed_tools,
    reach_connectors,
    real_save_run,
    tool_label,
)

URL = "https://mcp.acme.test/mcp"
ISSUER = "https://id.acme.test"
SIGN_IN = OAuthCredential(
    issuer=ISSUER, resource=URL, scopes=["read"], registration_published=True, client_document_accepted=False
)


def by_url(**fields: Any) -> CustomConnectorRecord:
    body = {"type": "mcp-url", "definition": {"url": URL}, "credential": {"kind": "none"}}
    return custom_record(**{**body, **fields})


def listed_by_save(**fields: Any) -> CustomConnectorRecord:
    return by_url(**{"type": LISTED_BY_SAVE.id, "definition": {"source": "one"}, **fields})


@pytest.fixture(autouse=True)
def remounted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The connectors the workers were told of.

    A command server is offered, every name is free, nothing holds a tool and no setting is a secret.
    """
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setitem(contract_types._CONNECTOR_TYPES, LISTED_BY_SAVE.id, LISTED_BY_SAVE)
    monkeypatch.setattr(edit, "require_connector_store", lambda: None)
    monkeypatch.setattr(save, "command_server_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(save, "refuse_taken_name", AsyncMock())
    monkeypatch.setattr(edit, "live_judged_config", AsyncMock())
    serve_stored_settings(monkeypatch)
    _held(monkeypatch)
    told: list[str] = []

    async def remount(connector_id: str) -> None:
        told.append(connector_id)

    monkeypatch.setattr(edit, "remount_on_every_worker", remount)
    return told


def _held(monkeypatch: pytest.MonkeyPatch, *tools: str) -> None:
    """The setting ``HOOK`` calls each of the served names ``tools``, and nothing over another."""

    async def holders(names: Sequence[str], _config: object) -> dict[str, list[ReferenceHolder]]:
        setting = holder_kinds.SETTING.holder(name="HOOK", summary="setting 'HOOK' names a tool")
        return {name: [setting] if name in tools else [] for name in names}

    monkeypatch.setattr(edit, "unpick_holders", holders)


def _stands(monkeypatch: pytest.MonkeyPatch, record: CustomConnectorRecord, *tools: str) -> None:
    """``record`` stands with a kept listing of ``tools``, and a write of it fails the test."""

    def opened() -> None:
        raise AssertionError("a transaction was opened")

    kept = KeptListing(
        title=record.connector_id, connector_id=record.connector_id, tools=listed_tools(*tools), listed_at=AT
    )
    monkeypatch.setattr(ownership, "read_custom_connector", AsyncMock(return_value=record))
    monkeypatch.setattr(edit, "read_connector_listings", AsyncMock(return_value=[kept]))
    monkeypatch.setattr(edit, "read_mounted_settings", AsyncMock(return_value=[]))
    monkeypatch.setattr(edit, "record_transaction", opened)
    monkeypatch.setattr("tai42_skeleton.ownership.owner_write.record_held", lambda _kind, _name: nullcontext())


# -- before the write -------------------------------------------------------------------------------


async def test_whoever_does_not_own_the_connector_does_not_edit_it(monkeypatch: pytest.MonkeyPatch) -> None:
    every_role_reads_every_feature(monkeypatch)
    _stands(monkeypatch, by_url(visibility="shared", shared_with=["bob"]))
    asked = AsyncMock()
    monkeypatch.setattr(save, "discover_or_refuse", asked)
    for caller in ("bob", "carol"):
        with bound_caller_identity(caller), pytest.raises(RecordOutOfReachError):
            await edit_connector("relay_0a1b2c3d", ConnectorEdit.model_validate({"credential": {"kind": "oauth"}}))
    asked.assert_not_awaited()


@pytest.mark.parametrize(
    ("given", "text"),
    [
        ({"name": "Relay"}, "connector name Relay must match"),
        ({"definition": {}}, "url is required"),
        ({"credential": {"kind": "form", "fields": []}}, None),
        ({"sandbox_profile": "lab"}, "sandbox_profile is not a field of type mcp-url"),
        ({"display_name": "two\nlines"}, "display_name"),
        ({"session_ttl_seconds": 0}, "invalid connector: session_ttl_seconds"),
    ],
)
async def test_an_edit_its_type_refuses_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any], text: str | None
) -> None:
    _stands(monkeypatch, by_url())
    if text is None:
        with pytest.raises(ValueError, match="a form credential declares at least one field"):
            ConnectorEdit.model_validate(given)
        return
    with pytest.raises(BadRequestError) as caught:
        await edit_connector("relay_0a1b2c3d", ConnectorEdit.model_validate(given))
    assert text in caught.value.message


@pytest.mark.parametrize(
    ("raised", "text"),
    [
        (HeldNameGoneError("gone"), "sandbox_profile lab is not yours or does not exist"),
        (RecordDisabledError(SANDBOX_PROFILE_KIND, "lab"), "sandbox profile lab is disabled"),
    ],
)
async def test_an_edit_to_a_sandbox_profile_out_of_the_owner_s_use_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, text: str
) -> None:
    _stands(monkeypatch, listed_by_save())
    monkeypatch.setattr(pointer, "resolve_sandbox_profile", AsyncMock(side_effect=raised))
    with pytest.raises(BadRequestError) as caught:
        await edit_connector("relay_0a1b2c3d", ConnectorEdit(sandbox_profile="lab"))
    assert (caught.value.message, caught.value.extra) == (text, {"field": "sandbox_profile"})


@pytest.mark.parametrize("field", ["type", "with"])
def test_the_type_and_the_share_are_not_edited(field: str) -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        ConnectorEdit.model_validate({field: "mcp-url"})


@pytest.mark.usefixtures("admin_caller")
async def test_a_connector_whose_tools_are_used_is_not_renamed(monkeypatch: pytest.MonkeyPatch) -> None:
    _stands(monkeypatch, by_url(), "send", "read")
    _held(monkeypatch, "relay__send")
    with pytest.raises(ConflictError) as caught:
        await edit_connector("relay_0a1b2c3d", ConnectorEdit(name="beacon"))
    assert caught.value.message.startswith(
        "connector relay cannot be renamed — held by:\n- setting 'HOOK' names a tool\nremove those references first"
    )


@pytest.mark.usefixtures("admin_caller")
async def test_a_used_tool_stays_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    _stands(monkeypatch, by_url(), "send", "read")
    _held(monkeypatch, "relay__send")
    with pytest.raises(ConflictError) as caught:
        await edit_connector("relay_0a1b2c3d", ConnectorEdit(exclude_tools=["send", "read"]))
    assert caught.value.message == "Relay: relay__send is used by:\n- setting 'HOOK' names a tool"


@pytest.mark.usefixtures("admin_caller")
@pytest.mark.parametrize("given", [{"name": "beacon"}, {"exclude_tools": ["send"]}])
async def test_a_preset_on_a_branch_of_a_tool_holds_it_though_no_worker_bound_the_branch(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any]
) -> None:
    _stands(monkeypatch, by_url(), "send", "read")
    monkeypatch.setenv("WRAP", "later")
    stored = MountedServerSettings(
        connector_id="relay_0a1b2c3d", sub_service=SUB_SERVICE_ID, extensions={"send": [["!ENV ${WRAP}"]]}
    )
    on_branch = PresetBody(base_tool="relay__send_later", description="d", fixed_kwargs={}, extensions=[])

    async def live(_op_name: str, extensions: Any) -> JudgedConfig:
        return await JudgedConfig.build(StoredPresets({"notify": on_branch}), {}, {}, extensions)

    monkeypatch.setattr(edit, "read_mounted_settings", AsyncMock(return_value=[stored]))
    monkeypatch.setattr(edit, "live_judged_config", live)
    monkeypatch.setattr(edit, "unpick_holders", unpick_holders)
    shared = FixtureRecord(owner="maker", visibility="shared", shared_with="*")
    registered_records(monkeypatch, {"presets": {"notify": shared}})

    with pytest.raises(ConflictError, match="preset 'notify' has base tool 'relay__send_later'"):
        await edit_connector("relay_0a1b2c3d", ConnectorEdit.model_validate(given))


async def test_a_changed_server_that_does_not_start_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    _stands(monkeypatch, listed_by_save())
    monkeypatch.setattr(save, "prepare_and_list", AsyncMock(side_effect=SaveStepFailedError("exit code 1")))
    with pytest.raises(BadRequestError) as caught:
        await edit_connector("relay_0a1b2c3d", ConnectorEdit(definition={"source": "two"}))
    assert caught.value.message == "Relay did not start: exit code 1"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ([], (40.0, 7.0)),
        ([{"probe_timeout_seconds": 60}], (40.0, 60.0)),
        ([{"call_timeout_seconds": 600, "probe_timeout_seconds": 60}], (600.0, 60.0)),
    ],
    ids=["none-stored", "one", "both"],
)
async def test_a_changed_server_is_listed_under_its_own_timeouts(
    monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, Any]], expected: tuple[float, float]
) -> None:
    monkeypatch.setenv("TAI_MCP_CALL_TIMEOUT_SECONDS", "40")
    monkeypatch.setenv("TAI_MCP_MCP_PROBE_TIMEOUT", "7")
    reset_all_settings()
    _stands(monkeypatch, listed_by_save())
    rows = [MountedServerSettings(connector_id="relay_0a1b2c3d", sub_service=SUB_SERVICE_ID, **own) for own in stored]
    monkeypatch.setattr(edit, "read_mounted_settings", AsyncMock(return_value=rows))
    started = AsyncMock(side_effect=SaveStepFailedError("exit code 1"))
    monkeypatch.setattr(save, "prepare_and_list", started)
    with pytest.raises(BadRequestError):
        await edit_connector("relay_0a1b2c3d", ConnectorEdit(definition={"source": "two"}))
    assert started.await_args is not None
    [server] = started.await_args.args
    assert (server.call_timeout_seconds, server.probe_timeout_seconds) == expected


async def test_an_edit_that_starts_the_server_is_refused_where_none_is_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    _stands(monkeypatch, listed_by_save())
    monkeypatch.setattr(save, "command_server_refusal", AsyncMock(return_value="The deployment runs no sandbox."))
    started = AsyncMock(side_effect=SaveStepFailedError("exit code 1"))
    monkeypatch.setattr(save, "prepare_and_list", started)
    with pytest.raises(BadRequestError, match=r"^The deployment runs no sandbox\.$"):
        await edit_connector("relay_0a1b2c3d", ConnectorEdit(definition={"source": "two"}))
    started.assert_not_awaited()


@pytest.mark.parametrize(
    "given", [{"description": "Mail"}, {"definition": {"source": "one", "accounts": ["mail"]}}], ids=["record", "field"]
)
async def test_an_edit_that_starts_nothing_stands_where_no_server_is_offered(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any]
) -> None:
    reach_connectors(monkeypatch, mail="one")
    refusal = AsyncMock(return_value="The deployment runs no sandbox.")
    monkeypatch.setattr(save, "command_server_refusal", refusal)
    prepared = await edit._prepare(listed_by_save(), ConnectorEdit.model_validate(given))
    assert prepared.listed is None
    assert given.items() <= prepared.fields.items()
    refusal.assert_not_awaited()


async def test_an_edit_does_not_hold_a_connector_of_several_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    _stands(monkeypatch, listed_by_save())
    reach_connectors(monkeypatch, mail="one", chat="many")
    with pytest.raises(BadRequestError) as caught:
        await edit_connector(
            "relay_0a1b2c3d", ConnectorEdit(definition={"source": "one", "accounts": ["mail", "chat"]})
        )
    assert caught.value.message == SEVERAL_ACCOUNTS


@pytest.mark.parametrize(
    ("given", "asked_with"),
    [
        ({"description": "Mail"}, None),
        ({"credential": {"kind": "oauth"}}, None),
        ({"credential": {"kind": "oauth", "client": {"client_id": "own"}}}, (URL, ISSUER)),
        ({"definition": {"url": f"{URL}/two"}}, (f"{URL}/two", None)),
    ],
    ids=["another field", "the same sign-in", "a client alone", "another address"],
)
async def test_the_sign_in_is_discovered_anew_only_for_another_address(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any], asked_with: tuple[str, str | None] | None
) -> None:
    asked = AsyncMock(return_value=discovered("https://other.acme.test", URL))
    monkeypatch.setattr(save, "discover_or_refuse", asked)
    prepared = await edit._prepare(by_url(credential=SIGN_IN), ConnectorEdit.model_validate(given))
    if asked_with is None:
        asked.assert_not_awaited()
    else:
        asked.assert_awaited_once_with(asked_with[0], bound_issuer=asked_with[1])
    moved = asked_with is not None and asked_with[1] is None
    assert prepared.fields["credential"]["issuer"] == ("https://other.acme.test" if moved else ISSUER)
    assert (prepared.client is None) == ("credential" not in given or "client" not in given["credential"])


def test_only_a_profile_a_key_and_a_session_life_are_taken_off_by_null() -> None:
    cleared = {"sandbox_profile": None, "runs_as": None, "session_ttl_seconds": None}
    given = ConnectorEdit.model_validate({**cleared, "description": None})
    assert given.record_fields() == cleared
    assert ConnectorEdit(description="").record_fields() == {"description": ""}


# -- the write --------------------------------------------------------------------------------------


@pytest.fixture
async def run(process_app_bound: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SaveRun]:
    async with real_save_run(monkeypatch, "one transaction over the tables an edit writes") as run:
        yield run


async def _created(run: SaveRun, made: Any = by_url, *tools: str, **fields: Any) -> CustomConnectorRecord:
    """A stored connector of alice's, a listing of ``tools`` kept where any is given."""
    name = run.name()
    record = made(connector_id=f"{name}_0a1b2c3d", name=name, **fields)
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        stored = await create_custom_connector(conn, record)
    if tools:
        await keep_listing(record.connector_id, record.connector_id, listed_tools(*tools))
    return stored


@pytest.mark.integration
@pytest.mark.parametrize(
    "given", [{"definition": {"url": f"{URL}/two"}}, {"credential": {"kind": "oauth"}}], ids=["address", "credential"]
)
async def test_a_changed_server_ends_every_connection_made_for_it(
    run: SaveRun, remounted: list[str], monkeypatch: pytest.MonkeyPatch, given: dict[str, Any]
) -> None:
    monkeypatch.setattr(save, "discover_or_refuse", AsyncMock(return_value=discovered(ISSUER, URL)))
    record, other = await _created(run), await _created(run)
    connections = [await run.connect(record, owner) for owner in ("alice", "bob")]
    of_other = await run.connect(other, "alice")

    edited = await edit_connector(record.connector_id, ConnectorEdit.model_validate(given))
    await wait_for_background_ends()

    assert edited.revoked_connections == 2
    assert [await run.state(each) for each in connections] == [("revoked", "Relay was changed")] * 2
    assert (await run.state(of_other))[0] == "connected"
    assert await read_custom_connector(record.connector_id) == edited.record
    assert remounted == [record.connector_id]


@pytest.mark.integration
async def test_an_edit_that_leaves_the_server_ends_nothing(run: SaveRun, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(save, "discover_or_refuse", AsyncMock(return_value=discovered(ISSUER, URL)))
    record = await _created(run, by_url, "send", credential=SIGN_IN)
    connection_id = await run.connect(record, "alice")
    await ConnectorClientStore().put_manual(record.connector_id, ISSUER, "first", "s3cret", "client_secret_post")
    given = {
        "description": "Mail",
        "definition": {"url": URL, "headers": {"X-Region": "eu"}},
        "credential": {"kind": "oauth", "client": {"client_id": "second"}},
    }

    edited = await edit_connector(record.connector_id, ConnectorEdit.model_validate(given))

    assert (edited.revoked_connections, edited.record.description) == (0, "Mail")
    assert edited.record.credential == SIGN_IN
    assert (await run.state(connection_id))[0] == "connected"
    client = await ConnectorClientStore().manual(record.connector_id)
    assert client is not None
    assert (client.client_id, client.client_secret, client.auth_method) == ("second", None, "none")
    assert len(await read_connector_listings(record.connector_id)) == 1


@pytest.mark.integration
async def test_a_session_life_is_set_kept_and_taken_off_and_ends_nothing(run: SaveRun) -> None:
    record = await _created(run)
    connection_id = await run.connect(record, "alice")
    before = await run.connections.store.get(connection_id)
    for given, life in (
        ({"session_ttl_seconds": 60}, 60),
        ({"description": "Mail"}, 60),
        ({"session_ttl_seconds": None}, None),
    ):
        edited = await edit_connector(record.connector_id, ConnectorEdit.model_validate(given))
        assert (edited.revoked_connections, edited.record.session_ttl_seconds) == (0, life)
        assert await read_custom_connector(record.connector_id) == edited.record
    assert await run.connections.store.get(connection_id) == before


@pytest.mark.integration
async def test_a_rename_moves_the_overlay_of_every_tool_and_branch(run: SaveRun) -> None:
    record, new_name = await _created(run, by_url, "send", "read"), run.name()
    await write_mounted_settings(
        MountedServerSettings(
            connector_id=record.connector_id, sub_service=SUB_SERVICE_ID, extensions={"send": [["later"]]}
        )
    )
    for tool in ("send", "send_later", "read"):
        await label_tool(f"{record.name}__{tool}", tool)

    edited = await edit_connector(record.connector_id, ConnectorEdit(name=new_name))

    assert (edited.record.connector_id, edited.record.name) == (record.connector_id, new_name)
    for tool in ("send", "send_later", "read"):
        assert await tool_label(f"{record.name}__{tool}") is None
        assert await tool_label(f"{new_name}__{tool}") == tool


@pytest.mark.integration
async def test_the_tools_not_offered_are_written_beside_the_extensions(run: SaveRun) -> None:
    record = await _created(run, by_url, "send", "read")
    for exclude in (["read"], []):
        await edit_connector(record.connector_id, ConnectorEdit(exclude_tools=exclude))
        [settings] = await read_mounted_settings(record.connector_id)
        assert (settings.sub_service, settings.include, settings.exclude) == (SUB_SERVICE_ID, [], exclude)
        await write_mounted_settings(settings.model_copy(update={"extensions": {"send": [["later"]]}}))
    await edit_connector(record.connector_id, ConnectorEdit(exclude_tools=["read"]))
    [settings] = await read_mounted_settings(record.connector_id)
    assert (settings.exclude, settings.extensions) == (["read"], {"send": [["later"]]})


@pytest.mark.integration
async def test_a_changed_source_lists_the_server_again_and_drops_a_gone_tool_s_overlay(
    run: SaveRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = await _created(run, listed_by_save, "send", "read")
    for tool in ("send", "read"):
        await label_tool(f"{record.name}__{tool}", tool)
    listing = AsyncMock(return_value=ListedServer(prepared={"lock.txt": "2"}, tools=listed_tools("read", "find")))
    monkeypatch.setattr(save, "prepare_and_list", listing)

    await edit_connector(record.connector_id, ConnectorEdit(description="Mail"))
    listing.assert_not_awaited()
    edited = await edit_connector(record.connector_id, ConnectorEdit(definition={"source": "two"}))

    assert edited.record.prepared == {"lock.txt": "2"}
    [kept] = await read_connector_listings(record.connector_id)
    assert [tool.name for tool in kept.tools] == ["read", "find"]
    assert await tool_label(f"{record.name}__send") is None
    assert await tool_label(f"{record.name}__read") == "read"


@pytest.mark.integration
async def test_an_edit_that_fails_leaves_everything_as_it_was(
    run: SaveRun, remounted: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record, new_name = await _created(run, by_url, "send"), run.name()
    connection_id = await run.connect(record, "alice")
    await label_tool(f"{record.name}__send", "send")
    monkeypatch.setattr(edit, "end_connections_on", AsyncMock(side_effect=ConnectionError("the database went away")))

    with pytest.raises(ConnectionError):
        await edit_connector(
            record.connector_id,
            ConnectorEdit(name=new_name, definition={"url": f"{URL}/two"}, exclude_tools=["send"]),
        )

    assert await read_custom_connector(record.connector_id) == record
    assert await read_mounted_settings(record.connector_id) == []
    assert await tool_label(f"{record.name}__send") == "send"
    assert (await run.state(connection_id))[0] == "connected"
    assert remounted == []
