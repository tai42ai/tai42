"""Make a connection of a credential, and re-make one with a new credential: the one rule of every way's kind."""

from __future__ import annotations

import dataclasses
import logging
import uuid
from collections.abc import Awaitable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionGrant, ConnectionRecord
from tai42_contract.connectors.providers import CredentialKind
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.steps import Account, StepRefusal
from tai42_contract.connectors.store import ConnectionAccountTakenError

from tai42_skeleton.connectors.connection_steps import connection_steps
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.discovery import same_issuer
from tai42_skeleton.connectors.providers.registry import ConnectorEntry
from tai42_skeleton.connectors.runtime.locks import clear_refresh_cooldown, connection_lock
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_record_with_blob
from tai42_skeleton.connectors.store.redis_pg import token_store

from .letting_go import revoke_grant, vendor_revocation_of
from .persist import (
    ConcurrentConnectionUpdateError,
    _persist,
    beside_the_private_one_text,
    persist_claiming_its_slot,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Credential:
    """What a way yielded: the credential, and the account it belongs to."""

    way: str
    kind: CredentialKind
    account: Account = field(default_factory=Account)
    access_token: SecretStr | None = None
    refresh_token: SecretStr | None = None
    expires_at: datetime | None = None
    granted_scopes: list[str] = field(default_factory=list)
    grant: ConnectionGrant | None = None
    config_values: Mapping[str, SecretStr] = field(default_factory=dict)

    def record_fields(self, written_at: datetime) -> dict[str, Any]:
        """The record's fields a connect and a reconnect write of the credential alone, the act's instant among them."""
        return {
            "way": self.way,
            "kind": self.kind,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "access_token_expires_at": self.expires_at,
            "granted_scopes": list(self.granted_scopes),
            "grant": self.grant,
            "config_values": dict(self.config_values),
            "credential_written_at": written_at,
        }


class StepRefusedError(ValueError):
    """A step of the connector's plugin refused the act; nothing is written."""

    def __init__(self, service: str, refusal: StepRefusal) -> None:
        """Say ``refusal``'s text as ``service``'s."""
        super().__init__(f"{service}: {refusal.text}")


async def asked_of_step[T](service: str, step: Awaitable[T]) -> T:
    """The answer of a connector's ``step``; its refusal is a :class:`StepRefusedError` naming ``service``."""
    try:
        return await step
    except StepRefusal as refusal:
        raise StepRefusedError(service, refusal) from refusal


def slot_held(entry: ConnectorEntry) -> bool | None:
    """The ``single`` of a connection of ``entry`` that claims its slot; ``None`` on a ``many`` connector."""
    return True if entry.cardinality == "one" else None


async def make_record(
    entry: ConnectorEntry, credential: Credential, *, owner: str, enabled_sub_services: Collection[str]
) -> ConnectionRecord:
    """A new connection of ``owner`` with ``credential``, as it is to be written; nothing is written here."""
    now = datetime.now(UTC)
    account = credential.account
    record = ConnectionRecord(
        **{
            "owner": owner,
            "connection_id": str(uuid.uuid4()),
            "connector_id": entry.descriptor.id,
            "connector_display_name": entry.display_name,
            "account_identity": account.identity,
            "details": dict(account.details),
            "enabled_sub_services": sorted(enabled_sub_services),
            "single": slot_held(entry),
            "created_at": now,
            **credential.record_fields(now),
        }
    )
    return await _accepted(entry, record)


async def remake(
    entry: ConnectorEntry, connection_id: str, credential: Credential, *, turned_on: Collection[str] = ()
) -> ConnectionRecord:
    """Give the connection ``connection_id`` the ``credential``, under its lock, and answer the record written.

    Its id, owner, visibility and the identity of its account are kept, and its enabled sub-services
    with ``turned_on`` beside them. The refresh token of the grant it holds is kept where an
    ``oauth`` answer of that same grant carries none. The write claims the connector's slot. A
    refusal — the account, a step, the slot, a peer's write — leaves the record as it is, its grant
    unrevoked. A held grant left for another kind of way is revoked once the new credential is
    written, and the vendor's answer is then written as the record's ``vendor_revocation``, ``None``
    until it is.
    """
    async with connection_lock(connection_id):
        record, started_blob = await load_record_with_blob(connection_id, durable=True)
        account = credential.account
        leaves_its_grant = record.holds_grant and credential.kind != "oauth"
        remade = await _accepted(
            entry,
            record.rewritten(
                {
                    **_keeping_the_refresh_token(entry, record, credential).record_fields(datetime.now(UTC)),
                    "connector_display_name": entry.display_name,
                    "account_identity": record.account_identity or account.identity,
                    "details": {**record.details, **account.details},
                    "enabled_sub_services": sorted({*record.enabled_sub_services, *turned_on}),
                    "scopes_wanted": [],
                    "state": "connected",
                    "state_text": None,
                    "vendor_revocation": None if leaves_its_grant else record.vendor_revocation,
                    "single": slot_held(entry),
                }
            ),
        )
        written_blob = await persist_claiming_its_slot(
            remade,
            beside_the_private_one_text(entry.descriptor.noun.one, entry.display_name),
            expected_blob=started_blob,
        )
        # The credential is new: a cooldown a failing refresh of the old one armed would refuse it.
        await clear_refresh_cooldown(connection_id)
        if leaves_its_grant:
            return await _let_go_of_the_left_grant(record, remade, written_blob)
    return remade


async def _let_go_of_the_left_grant(
    left: ConnectionRecord, remade: ConnectionRecord, written_blob: bytes
) -> ConnectionRecord:
    """Revoke the grant ``left`` holds and write the vendor's answer on ``remade``, stored as ``written_blob``.

    Answers the record this act wrote last. A connection another write has met since keeps that write.
    """
    answer = vendor_revocation_of(await revoke_grant(left))
    answered = remade.rewritten({"vendor_revocation": answer})
    try:
        await _persist(answered, expected_blob=written_blob)
    except (ConcurrentConnectionUpdateError, ConnectionNotFoundError):
        # The new credential was written, and the answer tells of the grant it replaced alone.
        logger.warning(
            "connectors: the vendor's answer %s of the grant connection %s left is not written: another write met it",
            answer,
            left.connection_id,
        )
        return remade
    return answered


async def _accepted(entry: ConnectorEntry, record: ConnectionRecord) -> ConnectionRecord:
    """``record`` with what the connector's ``after_connect`` step adds to its details, its account checked first."""
    await _refuse_a_held_account(entry, record)
    after_connect = connection_steps(entry.descriptor.id).after_connect
    if after_connect is None:
        return record
    added = await asked_of_step(entry.display_name, after_connect(record))
    return record.rewritten({"details": {**record.details, **added}}) if added else record


async def _refuse_a_held_account(entry: ConnectorEntry, record: ConnectionRecord) -> None:
    """Refuse the account of a ``many`` connector's ``record`` where another connection holds it."""
    if entry.cardinality == "one" or record.account_identity is None:
        return
    holder = await token_store().account_connection(record.connector_id, record.account_identity)
    if holder is not None and holder.facts.connection_id != record.connection_id:
        raise ConnectionConflictError(str(ConnectionAccountTakenError(record.account_identity)))


def _keeping_the_refresh_token(entry: ConnectorEntry, record: ConnectionRecord, credential: Credential) -> Credential:
    """``credential`` with ``record``'s refresh token where the answer of its own grant carries none."""
    if (
        credential.kind != "oauth"
        or credential.refresh_token is not None
        or record.refresh_token is None
        or not _same_grant(record.grant, credential.grant)
    ):
        return credential
    # The refresh token makes an answer without ``expires_in`` assume the default life.
    expires_at = credential.expires_at or oauth_client.expiry_without_expires_in(
        has_refresh_token=True, guarded=entry.descriptor.is_discovered
    )
    return dataclasses.replace(credential, refresh_token=record.refresh_token, expires_at=expires_at)


def _same_grant(old: ConnectionGrant | None, new: ConnectionGrant | None) -> bool:
    """Whether two grants come from the same authorization server and client (two ``None`` grants are equal)."""
    if old is None or new is None:
        return old is None and new is None
    return same_issuer(old.issuer, new.issuer) and old.client_id == new.client_id
