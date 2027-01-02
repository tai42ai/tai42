"""The create of a custom connector: everything it needs is checked, then its record lands in one transaction."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND, CustomConnectorRecord
from tai42_contract.ownership import created_ownership
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

from tai42_skeleton.connectors.custom.descriptor import SUB_SERVICE_ID
from tai42_skeleton.connectors.custom.record import new_connector_id
from tai42_skeleton.connectors.custom.save import (
    GivenCredential,
    GivenOAuth,
    check_new_name,
    declared_credential,
    listed_at_the_save,
    record_transaction,
    refuse_where_not_offered,
    refused_as_bad_request,
    saved_record,
    server_url,
)
from tai42_skeleton.connectors.custom.store import create_custom_connector
from tai42_skeleton.connectors.custom.validation import check_credential_kind, check_definition, declared_type
from tai42_skeleton.connectors.fleet import remount_on_every_worker
from tai42_skeleton.connectors.managed_listing import mounted_title
from tai42_skeleton.connectors.store.listing_store import keep_listing
from tai42_skeleton.operations.connector_store_gate import require_connector_store
from tai42_skeleton.operations.ownership_acts import ShareWith
from tai42_skeleton.ownership.check import check_share_with
from tai42_skeleton.ownership.standing import creating_owner, owned_create


class ConnectorCreate(BaseModel):
    """What a maker gives to create a connector."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    display_name: str
    description: str = ""
    category: str = "other"
    type: str
    sandbox_profile: str | None = None
    runs_as: str | None = None
    session_ttl_seconds: int | None = None
    definition: dict[str, Any]
    credential: GivenCredential
    share_with: ShareWith | None = Field(
        default=None,
        alias="with",
        description="The principals the connector is shared with, or '*' for the whole deployment.",
    )


async def create_connector(given: ConnectorCreate) -> CustomConnectorRecord:
    """Create the connector ``given`` declares, the acting principal's, and mount it on every worker.

    It runs to its end whatever its caller's wait.
    """
    require_connector_store()
    return await finish_through_cancellation(_create(given), what=f"the create of connector {given.name}")


async def _create(given: ConnectorCreate) -> CustomConnectorRecord:
    with refused_as_bad_request():
        connector_type = declared_type(given.name, given.type)
    await refuse_where_not_offered(connector_type)
    await check_new_name(given.name)
    with refused_as_bad_request():
        check_definition(given.name, connector_type, given.definition)
        check_credential_kind(given.name, connector_type, given.credential.kind)
    url = server_url(connector_type, given.definition) if isinstance(given.credential, GivenOAuth) else None
    credential, client = await declared_credential(given.credential, url)
    now = datetime.now(UTC)
    fields = {
        **created_ownership(creating_owner(CUSTOM_CONNECTOR_KIND)),
        **given.model_dump(exclude={"credential", "share_with"}),
        "connector_id": new_connector_id(given.name),
        "credential": credential.model_dump(),
        "created_at": now,
        "updated_at": now,
    }
    record, descriptor = await saved_record(fields, connector_type)
    if given.share_with is not None:
        with refused_as_bad_request():
            record = record.reshared(given.share_with)
        await check_share_with(given.share_with)
    listed = None
    if connector_type.listing == "write":
        listed = await listed_at_the_save(record, descriptor, None)
        record = record.rewritten({"prepared": listed.prepared})
    async with owned_create(CUSTOM_CONNECTOR_KIND), record_transaction() as tx:
        created = await create_custom_connector(tx.conn, record)
        if client is not None:
            await client.store(created.connector_id, tx.conn)
        if listed is not None:
            title = mounted_title(descriptor, SUB_SERVICE_ID)
            await keep_listing(title, created.connector_id, listed.tools, conn=tx.conn)
    await remount_on_every_worker(created.connector_id)
    return created


__all__ = ["ConnectorCreate", "create_connector"]
