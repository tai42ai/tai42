"""End every connection of a connector whose act ends the server they were made for.

An act reads what lets go of the connections before its own write (:func:`read_ending`), writes them
``revoked`` in one statement — in its transaction (:func:`end_connections_on`), or by itself
(:func:`end_connections`) — and settles them once that has committed (:func:`settle_ended`): each
credential let go of at its service, the outcome written on its record.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tai42_contract.connectors.models import VendorRevocation
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_kit.clients.background_end import end_in_background

from tai42_skeleton.connectors.connection_steps import connection_steps
from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.session_ttl import session_ttl
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_connection, session_end
from tai42_skeleton.connectors.store.redis_pg import EndedConnection, RedisPgConnectorTokenStore

from .letting_go import LettingGo, let_go, vendor_revocation_of
from .persist import _persist
from .revocation import revoked_record

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConnectorEnding:
    """A connector whose connections an act ends, and what lets go of them, as both stood before the act's write."""

    connector_id: str
    means: LettingGo


def changed_text(display_name: str) -> str:
    """The state's text of a connection ended by a change of its connector."""
    return f"{display_name} was changed"


def deleted_text(display_name: str) -> str:
    """The state's text of a connection ended with its connector."""
    return f"{display_name} does not exist (deleted)"


async def read_ending(descriptor: ConnectorDescriptor) -> ConnectorEnding:
    """What an act that is about to change or delete ``descriptor``'s connector ends its connections with."""
    clients = await client_store.active_client_store().of_connector(descriptor.id)
    revoke = connection_steps(descriptor.id).revoke
    return ConnectorEnding(descriptor.id, LettingGo(descriptor=descriptor, revoke=revoke, clients=clients))


async def end_connections_on(conn: Any, ending: ConnectorEnding, state_text: str) -> list[EndedConnection]:
    """Write every connection of ``ending``'s connector not ``revoked`` so, with ``state_text``, on ``conn``.

    ``conn`` is the act's transaction: once it has committed, the answer is :func:`settle_ended`'s.
    """
    return await RedisPgConnectorTokenStore().end_connections_on(
        conn,
        ending.connector_id,
        state_text=state_text,
        session_expires_at=session_end(session_ttl(ending.connector_id)),
    )


async def end_connections(ending: ConnectorEnding, state_text: str, *, wait: bool = False) -> int:
    """End every connection of ``ending``'s connector in a write of its own, settle them, and answer how many."""
    ended = await RedisPgConnectorTokenStore().end_connections(
        ending.connector_id, state_text=state_text, session_expires_at=session_end(session_ttl(ending.connector_id))
    )
    await _let_go_of(ending, ended, wait=wait)
    return len(ended)


async def settle_ended(ending: ConnectorEnding, ended: Sequence[EndedConnection], *, wait: bool = False) -> None:
    """After the act's commit: no cache serves an ``ended`` connection, and each is let go of at its service.

    The act waits for no service: that part runs in the background, or, under ``wait``, before this
    returns — for a command whose process ends with it.
    """
    await RedisPgConnectorTokenStore().uncache_ended(ended)
    await _let_go_of(ending, ended, wait=wait)


async def _let_go_of(ending: ConnectorEnding, ended: Sequence[EndedConnection], *, wait: bool) -> None:
    if not ended:
        return
    work = _let_go_of_each(ending, ended)
    if wait:
        await work
    else:
        end_in_background(work, what=f"letting go of the ended connections of connector {ending.connector_id}")


async def _let_go_of_each(ending: ConnectorEnding, ended: Sequence[EndedConnection]) -> None:
    for one in ended:
        connection_id = one.was.facts.connection_id
        try:
            outcome = await let_go(one.was, ending.means)
            answer = None if outcome is None else vendor_revocation_of(outcome)
        except Exception:
            logger.exception("connectors: letting go of the ended connection %s failed", connection_id)
            answer = "failed"
        if answer is None:
            continue
        try:
            await _write_answer(connection_id, answer)
        except Exception:
            # The others are still to be let go of, and this one is revoked whatever its answer.
            logger.exception(
                "connectors: the vendor's answer %s of connection %s is not written", answer, connection_id
            )


async def _write_answer(connection_id: str, answer: VendorRevocation) -> None:
    """Write the vendor's ``answer`` on the ended record, unless another write has met it since."""
    async with connection_lock(connection_id):
        try:
            connection = await load_connection(connection_id, include_expired=True, durable=True)
        except ConnectionNotFoundError:
            return
        facts = connection.facts
        if connection.blob:
            return
        await _persist(revoked_record(facts, answer, state_text=facts.state_text), expected_blob=connection.blob)
