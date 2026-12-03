"""When the engine is up — the one rule — and its start, its credentials' placement and its shutdown.

A start or a placement that raises fails the session, ``start_failed`` or ``placement_failed``,
with the step's ending; one the kind fails on its own terms is its ``rt.fail``, written through the
holder with the same ending. A shutdown's failure is read by whether the session has ended. While
the engine stays up between turns, the credentials are resolved and placed again before the first
connection's token expires.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import SecretStr
from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_kit.sessions.credentials import CREDENTIAL_UNRESOLVED, CredentialUnresolvedError
from tai42_kit.settings.base import present_env_value

from tai42_skeleton.authz.execution import execution_identity_scope, rebuild_execution_identity
from tai42_skeleton.connectors.runtime.refresh import SAFETY_MARGIN_SECONDS
from tai42_skeleton.connectors.runtime.resolver import (
    resolve_shared_connection,
    resolve_signin_connection,
    signin_refusal,
)
from tai42_skeleton.runs.connections_used import connection_used_record
from tai42_skeleton.sessions.actor.failure import (
    Ending,
    fail_session,
    fails_under,
    kind_step,
    nothing_more,
    write_error,
)
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.ended import has_ended


def _work_holds_engine(held: HeldSession) -> bool:
    return bool(held.record.open_work) or held.record.keep_running


def engine_wanted_between_turns(held: HeldSession) -> bool:
    """Whether the engine stays up with no turn running: open work, or ``keep_running`` on a session not ended."""
    return not has_ended(held.record, datetime.now(UTC)) and _work_holds_engine(held)


def engine_down_between_turns(held: HeldSession) -> bool:
    """Whether the engine goes down with no turn running.

    It does on a session not ended with no open work and no ``keep_running``; an ended session's
    engine is brought down by the command that ends it.
    """
    return not has_ended(held.record, datetime.now(UTC)) and not _work_holds_engine(held)


async def bring_engine_down_between_turns(held: HeldSession, runtime: SessionRuntime) -> None:
    """Shut the engine down with no turn running and nothing wanting it; a failed shutdown fails the session."""
    failure = await shutdown_engine(held, runtime)
    if failure is not None:
        await fail_session(held, "shutdown_failed", failure)


async def start_engine(held: HeldSession, runtime: SessionRuntime, ending: Ending) -> bool:
    """Bring the engine up where it is down; ``False`` where its start failed and the session is ``failed``."""
    if held.engine_up:
        return True
    if not await kind_step(held, ending, held.kind.start(runtime), fails_under(held, "start_failed", ending)):
        return False
    held.engine_up = True
    return True


async def resolve_credentials(held: HeldSession, identity: Any) -> None:
    """Resolve the kind's credentials fresh for the session's owner into ``held.credentials``.

    The credential settings' values; the sign-in credential in its one order — the owner's
    connection of the kind's connector (or the deployment's shared one), else the fall-back
    setting's value where it is set, else the refusal —; and each shared connection the kind's
    ``connections_setting`` lists, resolved as ``identity`` under the connection's id. A connection
    the resolver refuses is ``CredentialUnresolvedError`` with the resolver's text.
    """
    try:
        await _resolve_into(held, identity)
    except ConnectionRefusedByResolverError as exc:
        raise CredentialUnresolvedError(str(exc)) from exc


async def _resolve_into(held: HeldSession, identity: Any) -> None:
    kind = held.kind
    credentials: dict[str, Any] = {}
    record: list[dict[str, Any]] = []
    for setting in kind.credential_settings:
        value = present_env_value(os.environ, setting)
        if value is not None:
            credentials[setting] = SecretStr(value)
    if kind.signin_connector is not None:
        connection = await resolve_signin_connection(kind.signin_connector, held.record.owner)
        if connection is not None:
            credentials[kind.signin_connector] = connection
            record.append(connection_used_record(connection))
        elif kind.signin_fallback_setting is not None and (
            fallback := present_env_value(os.environ, kind.signin_fallback_setting)
        ):
            credentials[kind.signin_fallback_setting] = SecretStr(fallback)
            record.append({"setting": kind.signin_fallback_setting})
        else:
            raise CredentialUnresolvedError(str(signin_refusal(kind.signin_connector, held.record.owner)))
    if kind.connections_setting is not None:
        if identity is None:
            raise CredentialUnresolvedError(
                f"session {held.session_id}'s identity cannot be bound to resolve its connections"
            )
        with execution_identity_scope(identity):
            for connection_id in _listed_connections(kind.connections_setting):
                shared = await resolve_shared_connection(kind.connections_setting, connection_id)
                credentials[connection_id] = shared
                record.append(connection_used_record(shared))
    held.credentials = credentials
    held.credential_record = record
    expiries = [
        value.expires_at for value in credentials.values() if isinstance(value, ResolvedConnection) and value.expires_at
    ]
    margin = timedelta(seconds=SAFETY_MARGIN_SECONDS)
    held.credentials_due = min(expiries) - margin if expiries else None


def _listed_connections(setting: str) -> list[str]:
    """The connection ids the setting's value lists; unset lists none, and a value that is no list is refused."""
    value = present_env_value(os.environ, setting)
    if value is None:
        return []
    try:
        listed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise CredentialUnresolvedError(f"{setting} is not a list of connection ids: {exc}") from exc
    if not isinstance(listed, list) or not all(isinstance(item, str) and item for item in listed):
        raise CredentialUnresolvedError(f"{setting} is not a list of connection ids")
    return listed


async def refresh_credentials(held: HeldSession, runtime: SessionRuntime) -> None:
    """Resolve the kind's credentials again while the engine stays up between turns, and have the kind place them.

    A refusal writes the session's ``error {code: "credential_unresolved"}`` and the engine goes on
    with what it has; a placement that fails is the one rule's failure, ending nothing more.
    """
    try:
        await resolve_credentials(held, await rebuild_execution_identity(held.record.key or held.record.owner))
    except CredentialUnresolvedError as exc:
        held.credentials_due = None
        await write_error(held, 0, CREDENTIAL_UNRESOLVED, str(exc))
        return
    await place_credentials(held, runtime, nothing_more)


async def place_credentials(held: HeldSession, runtime: SessionRuntime, ending: Ending) -> bool:
    """Hand the resolved credentials to the kind to place; ``False`` where the placement failed."""
    placement = held.kind.place_credentials(runtime)
    return await kind_step(held, ending, placement, fails_under(held, "placement_failed", ending))


async def shutdown_engine(held: HeldSession, runtime: SessionRuntime) -> str | None:
    """Call ``kind.shutdown`` with the compute up; the failure it carries, or a raise's text, else ``None``."""
    held.require_hold()
    if held.sandbox is None:
        return None
    try:
        result = await held.kind.shutdown(runtime)
        failure = result.failure
    except Exception as exc:
        failure = str(exc) or type(exc).__name__
    held.engine_up = False
    return failure


__all__ = [
    "bring_engine_down_between_turns",
    "engine_down_between_turns",
    "engine_wanted_between_turns",
    "place_credentials",
    "refresh_credentials",
    "resolve_credentials",
    "shutdown_engine",
    "start_engine",
]
