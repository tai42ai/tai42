"""The open: a new session from a template the opener may use, counted against their open-sessions limit.

The route reads the template through the one check, the kind's registration, the tier the opener's
network reach and the deployment ceiling give, and the kind's state lifetime and engine hosts; then,
under the person's lock, counts the open sessions and writes the record with its ``open`` command in
one transaction, and tries the hold.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import OwnershipAct
from tai42_contract.sandbox.models import SandboxNetwork
from tai42_contract.sandbox.policy import network_openness
from tai42_contract.sessions import AgentTemplate, ExpiryCause, ForkedFrom
from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.access_control.user import acting_key
from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError, ConflictError, LimitReachedError, NotFoundError, operation
from tai42_skeleton.operations.limits import (
    EffectiveLimits,
    effective_limits,
    person_count_lock,
    register_usage_count,
)
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.sessions import SessionView
from tai42_skeleton.operations.sessions.kind_registry import installed_kind
from tai42_skeleton.operations.sessions.pinned_template import template_at
from tai42_skeleton.operations.sessions.session_holds import try_hold
from tai42_skeleton.operations.sessions.session_views import caller, session_view
from tai42_skeleton.operations.sessions.template_ownership import reached_build_sources, reached_template
from tai42_skeleton.operations.sessions.template_store import agent_template_store
from tai42_skeleton.sessions.kind_reads import KindDeclarationError, read_engine_hosts, read_state_lifetime
from tai42_skeleton.sessions.store import count_open_sessions, read_record
from tai42_skeleton.sessions.writes import session_write

register_usage_count("max_open_sessions", count_open_sessions)

_INSERT_SQL = (
    "INSERT INTO sessions (id, owner, key, forked_from, agent, agent_version, kind, state, keep_running, "
    "network, opened_at, expires_at, expiry_cause, kind_state_until, idle_shutdown_seconds) "
    "VALUES (%(id)s, %(owner)s, %(key)s, %(forked_from)s, %(agent)s, %(agent_version)s, %(kind)s, "
    "'opening', %(keep_running)s, %(network)s, %(now)s, %(expires_at)s, %(expiry_cause)s, %(kind_state_until)s, "
    "%(idle)s)"
)


class SessionOpen(BaseModel):
    """The open's body: the template, its version (the newest without one), and whether the engine stays up."""

    model_config = ConfigDict(extra="forbid")

    agent: str = Field(min_length=1)
    agent_version: int | None = Field(default=None, ge=1)
    keep_running: bool | None = None


def network_tier(template: AgentTemplate, reach: str) -> SandboxNetwork:
    """The tier a session of ``template`` opens on under the opener's ``reach``; a tier neither allows is refused."""
    ceiling = instance.app.sandboxes.sandbox_policy().egress
    if template.network is not None and network_openness(template.network) > network_openness(ceiling):
        raise BadRequestError(f"network {template.network} is above the deployment ceiling {ceiling}")
    if reach == "tools-only":
        if template.network is not None and template.network != "none":
            raise BadRequestError(
                f"your network reach is platform tools only; agent {template.name} asks for network {template.network}"
            )
        return "none"
    return template.network if template.network is not None else ceiling


async def opened_template(name: str, version: int | None) -> AgentTemplate:
    """The template ``name`` at ``version`` (its newest without one), once the one check lets the caller use it.

    Its skill sources are read through the one check too.
    """
    await reached_template(name, OwnershipAct.USE)
    if version is None:
        version, _ = await agent_template_store().active(name)
    try:
        template = await template_at(name, version)
    except LookupError as exc:
        raise NotFoundError(f"agent {name} has no version {version}") from exc
    await reached_build_sources(template)
    return template


def kind_declarations(template: AgentTemplate) -> int | None:
    """The kind's state lifetime, its engine hosts read for their validity; an invalid declaration is a ``503``."""
    installed = installed_kind(template.kind)
    if installed is None:
        raise BadRequestError(f"kind {template.kind} is not registered")
    try:
        lifetime = read_state_lifetime(installed.kind)
        read_engine_hosts(installed.kind)
    except KindDeclarationError as exc:
        raise UnavailableError(str(exc)) from exc
    return lifetime


async def insert_counted(
    *,
    limits: EffectiveLimits,
    template: AgentTemplate,
    keep_running: bool,
    network: SandboxNetwork,
    state_lifetime: int | None,
    forked_from: ForkedFrom | None = None,
) -> str:
    """Count the opener's open sessions and insert the record with the command that opens it, under the person's lock.

    ``limits`` is the open seam's one read of the opener's per-person settings. The command is the
    new session's ``open``, or, for a fork, the source's ``fork`` naming the new
    session: the fork's start is that one write.
    """
    owner = caller()
    session_id = str(uuid.uuid4())
    async with person_count_lock(limits.person):
        used = await count_open_sessions(limits.person.principal_ids)
        limit = limits.values.max_open_sessions
        if used >= limit:
            raise LimitReachedError(f"you have {used} open sessions; the limit is {limit}. Close one to open another.")
        async with session_write() as write:
            now = await write.now()
            deadline = now + timedelta(seconds=limits.values.max_lifetime_seconds)
            kind_state_until = None if state_lifetime is None else now + timedelta(seconds=state_lifetime)
            cause: ExpiryCause = "lifetime"
            if kind_state_until is not None and kind_state_until < deadline:
                deadline, cause = kind_state_until, "kind_state"
            await write.execute(
                _INSERT_SQL,
                {
                    "id": session_id,
                    "owner": owner,
                    "key": acting_key(),
                    "forked_from": None if forked_from is None else Json(forked_from.model_dump(mode="json")),
                    "agent": template.name,
                    "agent_version": template.version,
                    "kind": template.kind,
                    "keep_running": keep_running,
                    "network": network,
                    "now": now,
                    "expires_at": deadline,
                    "expiry_cause": cause,
                    "kind_state_until": kind_state_until,
                    "idle": limits.values.idle_shutdown_seconds,
                },
            )
            if forked_from is None:
                await write.write_command(session_id, "open", {})
            else:
                await write.write_command(
                    forked_from.session, "fork", {"session": session_id, "turn": forked_from.turn}
                )
    return session_id


@operation(
    summary="Open a session",
    tags=["sessions"],
    errors=[BadRequestError, NotFoundError, ConflictError, LimitReachedError, UnavailableError, *USE_ERRORS],
    request_model=SessionOpen,
    response_model=SessionView,
)
async def open_session(
    agent: str, agent_version: int | None = None, keep_running: bool | None = None
) -> dict[str, Any]:
    """Open a session of the agent ``agent``: the record in ``opening``, its open run by its holder."""
    template = await opened_template(agent, agent_version)
    lifetime = kind_declarations(template)
    limits = await effective_limits(caller())
    network = network_tier(template, limits.values.network_reach)
    session_id = await insert_counted(
        limits=limits,
        template=template,
        keep_running=template.keep_running if keep_running is None else keep_running,
        network=network,
        state_lifetime=lifetime,
    )
    await try_hold(session_id)
    record = await read_record(session_id)
    if record is None:
        raise NotFoundError(f"session {session_id} is not yours or does not exist")
    return await session_view(record)


__all__ = ["SessionOpen", "insert_counted", "kind_declarations", "network_tier", "open_session", "opened_template"]
