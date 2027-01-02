"""The open: a new session from a template the opener may use, counted against their open-sessions limit.

The route reads the template through the one check, the kind's registration, the kind's state lifetime
and engine hosts, the template's sandbox profile in its owner's reach, the tier the profile's network,
the opener's network reach and the deployment ceiling give, and the environment the opener's environment
reach and the deployment's images allow; then, under the opener's standing and the person's lock, counts
the open sessions and writes the record, the profile's name and values on it, with its ``open`` command
in one transaction, and tries the hold. A record's fire key opens one the same way, its entry of the
session map written in that transaction. A fork's record is opened through the same door.

A version move meets the environment's refusal here too.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import HeldNameGoneError, OwnerEndedError, OwnershipAct
from tai42_contract.sandbox.models import SandboxNetwork
from tai42_contract.sandbox_profiles import SandboxProfile
from tai42_contract.sessions import SESSION_KIND, AgentTemplate, ExpiryCause, ForkedFrom
from tai42_contract.versioning.errors import DocumentVersionNotFoundError
from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.access_control.user import acting_key
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, LimitReachedError, NotFoundError
from tai42_skeleton.operations.limits.count_lock import person_count_lock
from tai42_skeleton.operations.limits.defaults import EnvironmentReach
from tai42_skeleton.operations.limits.effective import EffectiveLimits, effective_limits
from tai42_skeleton.operations.limits.usage import register_usage_count
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.sessions import SessionView
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim, claim_entry, serving_session
from tai42_skeleton.operations.sessions.session_views import caller, not_yours, session_view
from tai42_skeleton.ownership.standing import owned_create
from tai42_skeleton.sandbox_profiles.resolve import resolve_sandbox_profile
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.agent_sessions_lock import agent_sessions_lock
from tai42_skeleton.sessions.calling_session_reach import template_refusal
from tai42_skeleton.sessions.environment_reach import environment_refusal
from tai42_skeleton.sessions.kind_reads import KindDeclarationError, read_engine_hosts, read_state_lifetime
from tai42_skeleton.sessions.kind_registry import installed_kind
from tai42_skeleton.sessions.network_tier import network_refusal, opened_network
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.store import count_open_sessions, read_record
from tai42_skeleton.sessions.template_reach import reached_build_sources, reached_template
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.sessions.writes import session_write

register_usage_count("max_open_sessions", count_open_sessions)

_INSERT_SQL = (
    "INSERT INTO sessions (id, owner, key, origin, forked_from, agent, agent_version, kind, state, keep_running, "
    "sandbox_profile, network, cpu, memory_mb, disk_class, idle_seconds, opened_at, expires_at, expiry_cause, "
    "kind_state_until) "
    "VALUES (%(id)s, %(owner)s, %(key)s, %(origin)s, %(forked_from)s, %(agent)s, %(agent_version)s, %(kind)s, "
    "'opening', %(keep_running)s, %(sandbox_profile)s, %(network)s, %(cpu)s, %(memory_mb)s, %(disk_class)s, "
    "%(idle_seconds)s, %(now)s, %(expires_at)s, %(expiry_cause)s, %(kind_state_until)s)"
)


class SessionOpen(BaseModel):
    """The open's body: the template, its version (the active one without one), and whether the engine stays up."""

    model_config = ConfigDict(extra="forbid")

    agent: str = Field(min_length=1)
    agent_version: int | None = Field(default=None, ge=1)
    keep_running: bool | None = None


async def _opened_profile(template: AgentTemplate, owner: str) -> SandboxProfile:
    """The profile a session of ``template`` is made from, read in the reach of the template's ``owner``."""
    try:
        return await resolve_sandbox_profile(template.sandbox_profile, owner=owner)
    except HeldNameGoneError as exc:
        raise NotFoundError(str(exc)) from exc


def network_tier(agent: str, profile: SandboxProfile, reach: str) -> SandboxNetwork:
    """The tier a session of ``agent`` opens on: ``profile``'s network under the opener's ``reach``, or a refusal."""
    network = opened_network(profile.network, reach)
    refusal = network_refusal(network, reach, asker=f"agent {agent}", person="your")
    if refusal is not None:
        raise BadRequestError(refusal)
    return network


def refuse_environment_beyond_reach(template: AgentTemplate, reach: EnvironmentReach) -> None:
    """Refuse ``template`` to a session where its environment is not allowed now.

    Its kind, the opener's or the mover's ``reach`` and the deployment's images decide.
    """
    refusal = environment_refusal(template.kind, template.environment, reach)
    if refusal is not None:
        raise BadRequestError(refusal)


async def refuse_beyond_calling_session(template: AgentTemplate) -> None:
    """Refuse a session of ``template`` whose tools reach beyond the calling session's, from a session's turn."""
    refusal = await template_refusal(template)
    if refusal is not None:
        raise BadRequestError(refusal)


async def _template_and_owner(name: str, version: int | None) -> tuple[AgentTemplate, str]:
    ownership = await reached_template(name, OwnershipAct.USE)
    if version is None:
        version, _ = await agent_template_store().active(name)
    try:
        template = await template_at(name, version)
    except DocumentVersionNotFoundError as exc:
        raise NotFoundError(f"agent {name} has no version {version}") from exc
    await reached_build_sources(template)
    await refuse_beyond_calling_session(template)
    return template, ownership.owner


async def opened_template(name: str, version: int | None) -> AgentTemplate:
    """The template ``name`` at ``version`` (its active one without one), once the one check lets the caller use it.

    Each file its stored folders pin is read through the one check too, and from a session's turn its tools within
    that session's.
    """
    template, _owner = await _template_and_owner(name, version)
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
    profile: SandboxProfile,
    network: SandboxNetwork,
    state_lifetime: int | None,
    forked_from: ForkedFrom | None = None,
    claim: RecordKeyClaim | None = None,
) -> str:
    """Count the opener's open sessions and insert the record with the command that opens it, under the person's lock.

    ``limits`` is the open seam's one read of the opener's per-person settings. The record keeps ``profile``'s name
    and values for the session's life, ``network`` the tier it opens on. The command is the new session's
    ``open``, or, for a fork, the source's ``fork`` naming the new session: the fork's start is that one write.
    An open for a record's fire key (``claim``) first reads the key's entry under the lock and answers the session it
    names where that session serves the key — another first fire of the key opened it —; else the record carries the
    claim's ``origin`` and the entry names it, in the insert's write. The opener's standing is held around it all, so
    an end of the opener either lists the session or has the open refused
    (:class:`~tai42_contract.ownership.OwnerEndedError`).
    """
    session_id = str(uuid.uuid4())
    async with owned_create(SESSION_KIND) as owner, person_count_lock(limits.person):
        if claim is not None:
            serving = await serving_session(claim, owner=owner, agent=template.name)
            if serving is not None:
                return serving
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
                    "origin": None if claim is None else Json(claim.origin.model_dump(mode="json")),
                    "forked_from": None if forked_from is None else Json(forked_from.model_dump(mode="json")),
                    "agent": template.name,
                    "agent_version": template.version,
                    "kind": template.kind,
                    "keep_running": keep_running,
                    "sandbox_profile": profile.name,
                    "network": network,
                    "cpu": profile.cpu,
                    "memory_mb": profile.memory_mb,
                    "disk_class": profile.disk_class,
                    "idle_seconds": profile.idle_seconds,
                    "now": now,
                    "expires_at": deadline,
                    "expiry_cause": cause,
                    "kind_state_until": kind_state_until,
                },
            )
            if claim is not None:
                await claim_entry(write, claim, session_id)
            if forked_from is None:
                await write.write_command(session_id, "open", {})
            else:
                await write.write_command(
                    forked_from.session, "fork", {"session": session_id, "turn": forked_from.turn}
                )
    return session_id


async def opened_record(
    agent: str,
    agent_version: int | None,
    keep_running: bool | None,
    *,
    forked_from: ForkedFrom | None = None,
    claim: RecordKeyClaim | None = None,
) -> str:
    """Write the record of a session of the template ``agent`` the acting principal opens now; the session's id.

    Under their settings as they are: the template through the one check, the kind's declarations, the template's
    profile, the tier, the environment, then the counted insert. Every new record, an open's and a fork's, is
    written through here.
    """
    async with agent_sessions_lock(agent):
        template, owner = await _template_and_owner(agent, agent_version)
        lifetime = kind_declarations(template)
        limits = await effective_limits(caller())
        profile = await _opened_profile(template, owner)
        network = network_tier(agent, profile, limits.values.network_reach)
        refuse_environment_beyond_reach(template, limits.values.environment_reach)
        return await insert_counted(
            limits=limits,
            template=template,
            keep_running=template.keep_running if keep_running is None else keep_running,
            profile=profile,
            network=network,
            state_lifetime=lifetime,
            forked_from=forked_from,
            claim=claim,
        )


async def _opened(
    agent: str, agent_version: int | None, keep_running: bool | None, claim: RecordKeyClaim | None = None
) -> str:
    """Open a session of the template ``agent`` for the acting principal and try its hold; the session's id.

    For a record's fire key (``claim``), the session the key's entry names where it serves the key.
    """
    session_id = await opened_record(agent, agent_version, keep_running, claim=claim)
    await hold_and_serve(session_id)
    return session_id


@operation(
    summary="Open a session",
    tags=["sessions"],
    errors=[
        BadRequestError,
        NotFoundError,
        ConflictError,
        LimitReachedError,
        OwnerEndedError,
        UnavailableError,
        *USE_ERRORS,
    ],
    request_model=SessionOpen,
    response_model=SessionView,
)
async def open_session(
    agent: str, agent_version: int | None = None, keep_running: bool | None = None
) -> dict[str, Any]:
    """Open a session of the agent ``agent``: the record in ``opening``, its open run by its holder."""
    session_id = await _opened(agent, agent_version, keep_running)
    record = await read_record(session_id)
    if record is None:
        raise not_yours(session_id)
    return await session_view(record)


async def fire_session_opened(agent: str) -> str:
    """A session the acting principal opens of the template ``agent``, active version, for one fire, mapped to no key.

    Its ``origin`` is null; the open's refusals raise as the open route's.
    """
    return await _opened(agent, None, None)


async def record_key_session_opened(agent: str, claim: RecordKeyClaim) -> str:
    """The session a record's fire key goes to: its entry's, else one opened for it.

    Where the key's entry names no session that serves it, the acting principal opens one of the template ``agent``
    at its active version, the record's ``origin`` the claim's; the open's refusals raise as the open route's.
    """
    serving = await serving_session(claim, owner=caller(), agent=agent)
    if serving is not None:
        return serving
    return await _opened(agent, None, None, claim)


__all__ = [
    "SessionOpen",
    "fire_session_opened",
    "insert_counted",
    "kind_declarations",
    "network_tier",
    "open_session",
    "opened_record",
    "opened_template",
    "record_key_session_opened",
    "refuse_beyond_calling_session",
    "refuse_environment_beyond_reach",
]
