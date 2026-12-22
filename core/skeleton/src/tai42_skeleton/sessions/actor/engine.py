"""When the engine is up — the one rule — and its start, its credentials' placement and its shutdown.

On a session that has not ended, a start or a placement that raises fails the session, ``start_failed``
or ``placement_failed``, with the step's ending; one the kind fails on its own terms is its ``rt.fail``,
written through the holder with the same ending. While the engine stays up between turns, the credentials
are resolved and placed again before the first connection's token expires. The kind's ``start`` and ``shutdown`` are
marked in flight on the held session while they run.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import SecretStr
from tai42_contract.agent_kinds import ConnectionEntry, ConnectionsSetting, SessionRuntime
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_kit.sessions.credentials import CREDENTIAL_UNRESOLVED, CredentialUnresolvedError
from tai42_kit.settings.base import present_env_value

from tai42_skeleton.authz.execution import IdentityBindError, execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.connectors.runtime.refresh import SAFETY_MARGIN_SECONDS
from tai42_skeleton.connectors.runtime.resolver import (
    resolve_shared_connection,
    resolve_signin_connection,
    signin_refusal,
)
from tai42_skeleton.runs.connections_used import connection_used_record
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.sessions.actor.failure import (
    Ending,
    fails_under,
    kind_step,
    nothing_more,
    write_error,
)
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.turn_binds import bound_session_identity
from tai42_skeleton.sessions.connection_entries import connection_entries_of
from tai42_skeleton.sessions.ended import has_ended
from tai42_skeleton.sessions.signin_order import SigninFallback, SigninFallbackRefusedError, signin_credential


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


async def start_engine(held: HeldSession, runtime: SessionRuntime, ending: Ending) -> bool:
    """Bring the engine up where it is down.

    ``False`` where the step ended at the start's entry, the start not run, the step needing the engine taken at the
    kind's report before it; or at the start's exit: its failure, or the step needing the engine taken at the kind's
    report.
    """
    if held.engine_up:
        return True
    return await kind_step(held, ending, _start(held, runtime), fails_under(held, "start_failed", ending))


async def _start(held: HeldSession, runtime: SessionRuntime) -> None:
    """The kind's ``start``; the engine is up, with no call in flight, from its return on."""
    with held.engine_call_in_flight("start"):
        await held.kind.start(runtime)
    held.engine_up = True


async def resolve_credentials(held: HeldSession, identity: CallerIdentity) -> None:
    """Resolve the kind's credentials fresh for the session's owner into ``held.credentials``.

    The credential settings' values; the sign-in credential ``signin_credential`` reaches, or its
    refusal; and each entry the kind's ``connections_setting`` lists, its shared connection resolved as
    ``identity`` under the connection's id and the entries kept in ``held.connection_entries``. A
    value the entries' schema refuses, a connection the resolver refuses, or a fall-back value the
    order refuses, is ``CredentialUnresolvedError`` with the refusal's text.
    """
    try:
        await _resolve_into(held, identity)
    except (ConnectionRefusedByResolverError, SigninFallbackRefusedError) as exc:
        raise CredentialUnresolvedError(error_text(exc)) from exc


async def _resolve_into(held: HeldSession, identity: CallerIdentity) -> None:
    kind = held.kind
    credentials: dict[str, Any] = {}
    record: list[dict[str, Any]] = []
    for setting in kind.credential_settings:
        value = present_env_value(os.environ, setting)
        if value is not None:
            credentials[setting] = SecretStr(value)
    if kind.signin_connector is not None:
        signin = await signin_credential(
            kind.signin_connector, kind.signin_fallback_setting, held.record.owner, resolve_signin_connection
        )
        if signin is None:
            raise CredentialUnresolvedError(str(signin_refusal(kind.signin_connector, held.record.owner)))
        if isinstance(signin, SigninFallback):
            credentials[signin.setting] = SecretStr(signin.value)
            record.append({"setting": signin.setting})
        else:
            credentials[kind.signin_connector] = signin
            record.append(connection_used_record(signin))
    entries: Sequence[ConnectionEntry] = ()
    if kind.connections_setting is not None:
        entries = _listed_entries(kind.connections_setting)
        with execution_identity_scope(identity):
            for entry in entries:
                shared = await resolve_shared_connection(kind.connections_setting.name, entry.connection_id)
                credentials[entry.connection_id] = shared
                record.append(connection_used_record(shared))
    held.credentials = credentials
    held.connection_entries = entries
    held.credential_record = record
    expiries = [
        value.expires_at for value in credentials.values() if isinstance(value, ResolvedConnection) and value.expires_at
    ]
    margin = timedelta(seconds=SAFETY_MARGIN_SECONDS)
    held.credentials_due = min(expiries) - margin if expiries else None


def _listed_entries(declaration: ConnectionsSetting) -> Sequence[ConnectionEntry]:
    """The entries the setting's value lists; unset lists none, and a value its schema refuses is refused."""
    value = present_env_value(os.environ, declaration.name)
    if value is None:
        return ()
    try:
        return connection_entries_of(declaration, value)
    except ValueError as exc:
        raise CredentialUnresolvedError(error_text(exc)) from exc


async def refresh_credentials(held: HeldSession, runtime: SessionRuntime) -> None:
    """Resolve the kind's credentials again while the engine stays up between turns, and have the kind place them.

    A refusal writes the session's ``error {code: "credential_unresolved"}`` and the engine goes on
    with what it has; a placement that fails is the one rule's failure, ending nothing more.
    """
    try:
        await resolve_credentials(held, await bound_session_identity(held.record))
    except (IdentityBindError, CredentialUnresolvedError) as refusal:
        held.credentials_due = None
        await write_error(held, 0, CREDENTIAL_UNRESOLVED, error_text(refusal))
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
    with held.engine_call_in_flight("shutdown"):
        try:
            result = await held.kind.shutdown(runtime)
            failure = result.failure
        except Exception as exc:
            failure = error_text(exc)
    held.engine_up = False
    return failure


__all__ = [
    "engine_down_between_turns",
    "engine_wanted_between_turns",
    "place_credentials",
    "refresh_credentials",
    "resolve_credentials",
    "shutdown_engine",
    "start_engine",
]
