"""The owner's edit of a custom connector: a rename, a changed declaration, the tools it offers, its sign-in client.

Everything slow or asked elsewhere — a sign-in's discovery, the reach of the names the record holds, a
server started to be listed — is done before the owner's write lock is taken. Under it the record is read again and
the whole edit lands in one transaction: the record, its client, the server's settings and kept listing,
the overlay rows of its tools, and the end of the connections made for what it was. After the commit each
ended connection is let go of at its service, in the background, and every worker mounts the connector anew.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel, ConfigDict
from tai42_contract.connectors.types import (
    CUSTOM_CONNECTOR_KIND,
    ConnectorType,
    CustomConnectorRecord,
    CustomCredential,
    DefinitionField,
    OAuthCredential,
)
from tai42_contract.ownership import OwnershipAct
from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

from tai42_skeleton.app import instance
from tai42_skeleton.config.service.selection_holders import unpick_holders
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.connectors.command_server.server_save import ListedServer
from tai42_skeleton.connectors.custom.descriptor import SUB_SERVICE_ID
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.custom.ownership import stored_connector
from tai42_skeleton.connectors.custom.record import served_tool_names
from tai42_skeleton.connectors.custom.save import (
    GivenCredential,
    GivenOAuth,
    SignInClient,
    check_new_name,
    declared_credential,
    declared_record,
    listed_at_the_save,
    record_transaction,
    refuse_where_not_offered,
    refused_as_bad_request,
    saved_record,
    server_url,
)
from tai42_skeleton.connectors.custom.store import replace_custom_connector
from tai42_skeleton.connectors.custom.validation import check_credential_kind, check_definition, declared_type
from tai42_skeleton.connectors.fleet import remount_on_every_worker
from tai42_skeleton.connectors.managed_listing import mounted_server, mounted_title
from tai42_skeleton.connectors.service.connection_service.ending import (
    ConnectorEnding,
    changed_text,
    end_connections_on,
    read_ending,
    settle_ended,
)
from tai42_skeleton.connectors.store.listing_store import KeptListing, keep_listing, read_connector_listings
from tai42_skeleton.connectors.store.mounted_settings_store import (
    MountedServerSettings,
    read_mounted_settings,
    write_mounted_settings_on,
)
from tai42_skeleton.connectors.store.redis_pg import EndedConnection
from tai42_skeleton.manifest import selection_admits
from tai42_skeleton.operations.connector_store_gate import require_connector_store
from tai42_skeleton.operations.live_config import live_judged_config
from tai42_skeleton.operations.presets.delete import clear_overlay_rows
from tai42_skeleton.ownership.check import check_act
from tai42_skeleton.ownership.holders import holders_refusal, used_by_refusal
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.tools.binding.branch import branch_names, renamed_branches
from tai42_skeleton.tools.naming import normalized_name
from tai42_skeleton.versioning.transaction import PgTransaction

_OP_NAME: Final = "edit_connector"


class ConnectorEdit(BaseModel):
    """What a maker changes of a connector; a field absent is kept.

    ``sandbox_profile``, ``runs_as`` and ``session_ttl_seconds`` given as ``null`` are taken off the record;
    any other ``null`` is an absent field. ``exclude_tools`` are the tools not offered, by the
    server's own names, empty to offer every one.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    display_name: str | None = None
    description: str | None = None
    category: str | None = None
    sandbox_profile: str | None = None
    runs_as: str | None = None
    session_ttl_seconds: int | None = None
    definition: dict[str, Any] | None = None
    credential: GivenCredential | None = None
    exclude_tools: list[str] | None = None

    def record_fields(self) -> dict[str, Any]:
        """The record's fields given, but its credential."""
        given = self.model_dump(exclude={"credential", "exclude_tools"}, exclude_none=True)
        nullable = ("sandbox_profile", "runs_as", "session_ttl_seconds")
        cleared = {name: None for name in nullable if name in self.model_fields_set}
        return {**cleared, **given}


@dataclass(frozen=True)
class EditedConnector:
    """The connector as an edit left it, and how many connections the edit ended."""

    record: CustomConnectorRecord
    revoked_connections: int


@dataclass(frozen=True)
class _Prepared:
    """An edit ready to be written: the record's fields it sets, and what it writes beside the record."""

    fields: dict[str, Any]
    client: SignInClient | None
    listed: ListedServer | None
    exclude_tools: list[str] | None


async def edit_connector(connector_id: str, given: ConnectorEdit) -> EditedConnector:
    """Change the custom connector ``connector_id`` as ``given`` says, its owner's act.

    It runs to its end whatever its caller's wait.
    """
    require_connector_store()
    return await finish_through_cancellation(_edit(connector_id, given), what=f"the edit of connector {connector_id}")


async def _edit(connector_id: str, given: ConnectorEdit) -> EditedConnector:
    record = await stored_connector(connector_id)
    await check_act(record, OwnershipAct.EDIT, name=connector_id)
    prepared = await _prepare(record, given)
    async with owners_write(
        CUSTOM_CONNECTOR_KIND,
        connector_id,
        OwnershipAct.EDIT,
        read=lambda: stored_connector(connector_id),
    ) as standing:
        written, ending, ended = await _write(standing, prepared)
    if ending is not None:
        await settle_ended(ending, ended)
    await remount_on_every_worker(connector_id)
    return EditedConnector(record=written, revoked_connections=len(ended))


# -- before the lock -------------------------------------------------------------------------------


def _changed(before: CustomConnectorRecord, after: CustomConnectorRecord, fields: Sequence[DefinitionField]) -> bool:
    """Whether ``after`` holds another value than ``before`` in one of the definition ``fields``."""
    return any(before.definition.get(each.field) != after.definition.get(each.field) for each in fields)


async def _prepare(record: CustomConnectorRecord, given: ConnectorEdit) -> _Prepared:
    fields = given.record_fields()
    if given.name is not None and given.name != record.name:
        await check_new_name(given.name)
    name = given.name or record.name
    definition = record.definition if given.definition is None else given.definition
    with refused_as_bad_request():
        connector_type = declared_type(name, record.type)
        check_definition(name, connector_type, definition)
        if given.credential is not None:
            check_credential_kind(name, connector_type, given.credential.kind)
    credential, client = await _credential(record, given, connector_type, definition)
    fields["credential"] = credential.model_dump()
    edited, descriptor = await saved_record({**record.model_dump(), **fields}, connector_type)
    fields.update(runs_as=edited.runs_as, runs_as_fingerprint=edited.runs_as_fingerprint)
    listed = None
    starting = [field for field in connector_type.definition if field.starts]
    if connector_type.listing == "write" and _changed(record, edited, starting):
        await refuse_where_not_offered(connector_type)
        stored = await read_mounted_settings(record.connector_id)
        listed = await listed_at_the_save(edited, descriptor, stored[0] if stored else None)
        fields["prepared"] = listed.prepared
    return _Prepared(fields=fields, client=client, listed=listed, exclude_tools=given.exclude_tools)


async def _credential(
    record: CustomConnectorRecord, given: ConnectorEdit, connector_type: ConnectorType, definition: dict[str, Any]
) -> tuple[CustomCredential, SignInClient | None]:
    """The credential the edit leaves, a sign-in discovered anew where it is new or its server's address changed."""
    kept, chosen = record.credential, given.credential
    if chosen is None:
        if not isinstance(kept, OAuthCredential):
            return kept, None
        chosen = GivenOAuth()
    if not isinstance(chosen, GivenOAuth):
        return await declared_credential(chosen, None)
    url = server_url(connector_type, definition)
    if isinstance(kept, OAuthCredential) and url == server_url(connector_type, record.definition):
        return await declared_credential(chosen, url, standing=kept)
    return await declared_credential(chosen, url)


# -- under the lock --------------------------------------------------------------------------------


async def _still_used(
    standing: CustomConnectorRecord, stored: MountedServerSettings, names: Sequence[str]
) -> list[tuple[str, list[ReferenceHolder]]]:
    """Each of the served ``names`` something still uses, with what uses it.

    ``stored`` are the settings of ``standing``'s server, which give its tools their extension branches.
    """
    if not names:
        return []
    with refused_as_bad_request():
        server = mounted_server(custom_connector_entry(standing), SUB_SERVICE_ID, stored, None)
    by_tool = await unpick_holders(names, await live_judged_config(_OP_NAME, server.config.extensions))
    return [(name, by_tool[name]) for name in names if by_tool[name]]


def _own_names(listings: Sequence[KeptListing]) -> list[str]:
    return [tool.name for kept in listings for tool in kept.tools]


async def _offering(
    standing: CustomConnectorRecord,
    stored: MountedServerSettings,
    exclude: list[str],
    listings: Sequence[KeptListing],
    *,
    first: bool,
) -> MountedServerSettings:
    """The server's settings once ``exclude`` are its tools not offered; a tool still used is not taken away."""
    leaving = [
        normalized_name(standing.name, tool)
        for tool in _own_names(listings)
        if selection_admits(tool, stored.include, stored.exclude)
        and not selection_admits(tool, stored.include, exclude)
    ]
    if used := await _still_used(standing, stored, leaving):
        raise await used_by_refusal([(f"{standing.display_name}: {name}", holders) for name, holders in used])
    seal = await ConfigService.from_app().mounted_settings_seal(_OP_NAME)
    with refused_as_bad_request():
        return seal(stored.model_copy(update={"exclude": exclude}), None if first else stored)


async def _write(
    standing: CustomConnectorRecord, prepared: _Prepared
) -> tuple[CustomConnectorRecord, ConnectorEnding | None, Sequence[EndedConnection]]:
    """Write ``prepared`` over ``standing``, the record as read under the lock."""
    connector_id = standing.connector_id
    record, descriptor = declared_record({**standing.model_dump(), **prepared.fields})
    connector_type = declared_type(record.name, record.type)
    listings = await read_connector_listings(connector_id)
    rows = await read_mounted_settings(connector_id)
    settings = rows[0] if rows else MountedServerSettings(connector_id=connector_id, sub_service=SUB_SERVICE_ID)
    if record.name != standing.name:
        used = await _still_used(standing, settings, served_tool_names(standing.name, listings))
        if used:
            raise await holders_refusal(
                f"connector {standing.name} cannot be renamed",
                [holder for _name, holders in used for holder in holders],
                "remove those references first",
            )
    offered = None
    if prepared.exclude_tools is not None:
        offered = await _offering(standing, settings, prepared.exclude_tools, listings, first=not rows)
    ending = None
    ending_fields = [field for field in connector_type.definition if field.ends_connections]
    if record.credential != standing.credential or _changed(standing, record, ending_fields):
        ending = await read_ending(connector_type.compile(standing))
    ended: Sequence[EndedConnection] = ()
    async with record_transaction() as tx:
        written = await replace_custom_connector(tx.conn, record)
        if prepared.client is not None:
            await prepared.client.store(connector_id, tx.conn)
        tools = _own_names(listings)
        if prepared.listed is not None:
            listed = {tool.name for tool in prepared.listed.tools}
            await _drop_overlay(standing.name, [tool for tool in tools if tool not in listed], settings, tx)
            tools = [tool for tool in tools if tool in listed]
            await keep_listing(
                mounted_title(descriptor, SUB_SERVICE_ID), connector_id, prepared.listed.tools, conn=tx.conn
            )
        if record.name != standing.name:
            await _rename_overlay(standing.name, record.name, tools, settings, tx)
        if offered is not None:
            await write_mounted_settings_on(tx.conn, offered)
        if ending is not None:
            ended = await end_connections_on(tx.conn, ending, changed_text(record.display_name))
    return written, ending, ended


async def _drop_overlay(name: str, tools: Sequence[str], settings: MountedServerSettings, tx: PgTransaction) -> None:
    """Drop the overlay row of each of ``tools``, served under ``name``, and of its branches."""
    for tool in tools:
        served = normalized_name(name, tool)
        await clear_overlay_rows([served, *sorted(branch_names(served, settings.extensions.get(tool, [])))], tx)


async def _rename_overlay(
    name: str, new_name: str, tools: Sequence[str], settings: MountedServerSettings, tx: PgTransaction
) -> None:
    """Re-key the overlay row of each of ``tools`` and of its branches from under ``name`` to under ``new_name``."""
    overlay = instance.app.tool_meta.store
    for tool in tools:
        old, new = normalized_name(name, tool), normalized_name(new_name, tool)
        for before, after in [(old, new), *renamed_branches(old, new, settings.extensions.get(tool, []))]:
            await overlay.rename_tool(before, after, tx=tx)


__all__ = ["ConnectorEdit", "EditedConnector", "edit_connector"]
