"""A real Postgres world for the ownership acts: principal rows, neutral owned kinds, the outside effects recorded.

Principals and the two act tables live in the real database; the owned kinds are neutral in-memory
ones registered as a plugin registers them — a team kind that is told of what an end removes, a
personal kind and a connection kind — beside the real session kind over the real session table. A
connection's read through its service, its revocation at its vendor (one gone refused as the store
refuses it) and its removal, a session's holder, the notification sink, the policy-version bump, the
policy's version-history write and the owned keys' revocation are stood in for: each is proven by
its own module's tests.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.ownership import LockRecords, OwnedKind, OwnedRecord, RemovedRecords
from tai42_kit.ownership import whole_store_registration
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tests._store_sql import execute_store_sql, fetch_store_value, lock_waiters

from tai42_skeleton.access_control import policy_version, principal_lifecycle, role_apply, role_surface, roles
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError
from tai42_skeleton.ownership import completer, end_steps, principal_end, tells
from tai42_skeleton.sessions.ownership import session_registration

from .._env_gated_tiers import require_real_pg
from .._fakes.caller_identity import caller_identity
from .._fakes.team_kinds import GADGETS, KEEPSAKES, Gadget, Keepsake, TeamKindStore, removal_from
from .._platform_chains import apply_platform_chains
from ._held import Held


class Link(OwnedRecord):
    """A connection as the end reads it: its sharing, its ``state`` and the vendor's answer to its revocation."""

    ownership_kind: ClassVar[OwnedKind] = CONNECTION_KIND

    state: str = "ok"
    vendor_revocation: str | None = None


@dataclass
class ActsWorld:
    """The world's principals, its kinds' stores and every recorded outside effect."""

    admin: str
    second_admin: str
    maker: str
    service: str
    gadgets: TeamKindStore
    links: TeamKindStore
    keepsakes: dict[str, OwnedRecord]
    told: list[dict[str, Any]] = field(default_factory=list)
    vendor_answers: dict[str, str | None] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    removals_told: list[RemovedRecords] = field(default_factory=list)
    served: list[str] = field(default_factory=list)
    failing: set[str] = field(default_factory=set)

    def told_to(self, principal: str) -> list[str]:
        """The texts told to ``principal``."""
        return [call["message"] for call in self.told if call["address"].principal == principal]


async def add_principal(user_id: str, *, kind: str = "human", admin: bool = False, name: str | None = None) -> None:
    """A principal row and its own policy: an administrator's ``*`` scopes, or none."""
    await execute_store_sql(
        "INSERT INTO access_control_principals (user_id, kind, display_name) VALUES (%s, %s, %s)",
        (user_id, kind, name or user_id),
    )
    await execute_store_sql(
        "INSERT INTO access_control_policies (user_id, scopes) VALUES (%s, %s)", (user_id, ["*"] if admin else [])
    )


async def add_deployment_principal() -> None:
    """The deployment's own principal, seeded as the boot seeds it: under the seeded editor role."""
    await role_surface.seed_default_roles()
    await principal_lifecycle.seed_deployment_principal(roles.EDITOR_ROLE)


async def add_session(owner: str, *, ended: bool = False) -> str:
    """A session row of ``owner``'s, live or past its deadline."""
    session_id = f"s-{uuid.uuid4().hex[:12]}"
    expires = datetime.now(UTC) + (timedelta(hours=-1) if ended else timedelta(hours=1))
    await execute_store_sql(
        "INSERT INTO sessions (id, owner, agent, agent_version, kind, state, keep_running, "
        "sandbox_profile, network, idle_seconds, expires_at, expiry_cause) "
        "VALUES (%s, %s, 'assistant', 1, 'scripted', 'idle', false, 'default', "
        "'none', 600, %s, 'lifetime')",
        (session_id, owner, expires),
    )
    return session_id


async def column(sql: str, *params: Any) -> Any:
    """One value the database answers."""
    return await fetch_store_value(sql, params)  # type: ignore[arg-type]


async def lapse_ends(*principals: str) -> None:
    """Lapse the hold on every end record of ``principals``: its worker lost, the record the completer's to take."""
    await execute_store_sql(
        "UPDATE principal_ends SET lease_until = now() - interval '1 second' WHERE principal = ANY(%s)",
        (list(principals),),
    )


@contextmanager
def acting_as(principal: str | None) -> Iterator[None]:
    """Bind ``principal``'s request identity, or none."""
    if principal is None:
        yield
        return
    with execution_identity_scope(caller_identity(principal, is_admin=True)):
        yield


async def _until_finished_or_waiting(task: asyncio.Task[Any]) -> None:
    async def finished_or_waiting() -> bool:
        return task.done() or await lock_waiters() > 0

    await poll_until(finished_or_waiting)


async def interleave(held: Held, first: Awaitable[Any], second: Callable[[], Awaitable[Any]]) -> tuple[Any, Any]:
    """Run ``first`` up to ``held``, ``second`` until it finished or waits on a lock, then both to their end."""
    first_task = asyncio.ensure_future(first)
    await asyncio.wait_for(held.reached.wait(), WAIT_TIMEOUT_S)
    second_task = asyncio.ensure_future(second())
    await _until_finished_or_waiting(second_task)
    held.release()
    results = await asyncio.gather(first_task, second_task, return_exceptions=True)
    return results[0], results[1]


async def disable_the_maker(world: ActsWorld) -> None:
    """The administrator disables the maker."""
    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.maker, True)


def held_at_the_pass_s_lock(monkeypatch: pytest.MonkeyPatch, passed: OwnedKind = GADGETS) -> Held:
    """An end's worker held where its pass locks the records of the kind ``passed``."""
    held = Held(end_steps.lock_owned_records, when=lambda _conn, kind, _names: kind == passed.key)
    monkeypatch.setattr(end_steps, "lock_owned_records", held)
    return held


def _install(monkeypatch: pytest.MonkeyPatch, world: ActsWorld) -> TaiMCP:
    app = TaiMCP(name="ownership-acts")

    async def keepsakes_read_all() -> list[tuple[str, OwnedRecord]]:
        return list(world.keepsakes.items())

    async def keepsakes_rewrite(name: str, _as_read: OwnedRecord, new: OwnedRecord) -> None:
        world.keepsakes[name] = new

    async def told_of_removals(removed: RemovedRecords, _lock: LockRecords) -> None:
        if "told" in world.failing:
            raise RuntimeError("the told kind is down")
        world.removals_told.append(removed)

    for registration in (
        whole_store_registration(
            GADGETS,
            read_all=world.gadgets.read_all,
            rewrite=lambda name, as_read, new: world.gadgets.rewrite(name, as_read, new),
            remove_with_owner=removal_from(world.gadgets.records),
            told=told_of_removals,
        ),
        whole_store_registration(CONNECTION_KIND, read_all=lambda: world.links.read_all(), rewrite=world.links.rewrite),
        whole_store_registration(
            KEEPSAKES,
            read_all=keepsakes_read_all,
            rewrite=keepsakes_rewrite,
            remove_with_owner=removal_from(world.keepsakes),
        ),
        session_registration(),
    ):
        app.ownership.register(registration)
    monkeypatch.setattr(instance, "_app", app)

    async def revoke(connection_id: str) -> str | None:
        record = world.links.records.get(connection_id)
        if record is None:
            raise ConnectionNotFoundError(connection_id)
        if connection_id in world.failing:
            raise RuntimeError(f"vendor down for {connection_id}")
        world.revoked.append(connection_id)
        answer = world.vendor_answers.get(connection_id, "revoked")
        world.links.records[connection_id] = record.rewritten(
            {
                "state": "revoked",
                "vendor_revocation": answer,
                "access_token": None,
                "refresh_token": None,
                "access_token_expires_at": None,
                "config_values": {},
            }
        )
        return answer

    async def remove(connection_id: str) -> bool:
        world.removed.append(connection_id)
        return world.links.records.pop(connection_id, None) is not None

    async def load_link(connection_id: str, *, include_expired: bool, durable: bool) -> SimpleNamespace:
        assert (include_expired, durable) == (True, True)
        record = world.links.records.get(connection_id)
        if record is None:
            raise ConnectionNotFoundError(connection_id)
        return SimpleNamespace(facts=record)

    async def serve(session_id: str) -> None:
        world.served.append(session_id)

    async def notify(message: str, **fields: Any) -> dict[str, Any]:
        world.told.append({"message": message, **fields})
        return {}

    async def step_done(*_args: Any) -> None:
        return None

    async def lock(_interval: int) -> bool:
        return True

    async def history_written(*_args: Any) -> bool:
        return True

    monkeypatch.setattr(end_steps, "revoke_connection", revoke)
    monkeypatch.setattr(end_steps, "remove_revoked_connection", remove)
    monkeypatch.setattr(principal_end, "load_connection", load_link)
    monkeypatch.setattr(end_steps, "hold_and_serve", serve)
    monkeypatch.setattr(tells, "record_notification", notify)
    monkeypatch.setattr(role_apply, "ac_policy_store", lambda: SimpleNamespace(write=history_written))
    monkeypatch.setattr(principal_lifecycle, "ac_policy_store", lambda: SimpleNamespace(write=history_written))
    monkeypatch.setattr(principal_lifecycle, "revoke_owned_keys", step_done)
    monkeypatch.setattr(policy_version, "bump_policy_version", step_done)
    monkeypatch.setattr(completer, "_complete_lock", lock)
    return app


@pytest.fixture
async def acts_world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ActsWorld]:
    """The world, its principals' rows written and removed after the test."""
    require_real_pg("the principal guard's advisory locks")
    reset_all_settings()
    await apply_platform_chains()
    tag = uuid.uuid4().hex[:8]
    world = ActsWorld(
        admin=f"admin-{tag}",
        second_admin=f"second-{tag}",
        maker=f"maker-{tag}",
        service=f"bot-{tag}",
        gadgets=TeamKindStore({}),
        links=TeamKindStore({}),
        keepsakes={},
    )
    await add_principal(world.admin, admin=True, name="Ada")
    await add_principal(world.second_admin, admin=True, name="Bea")
    await add_principal(world.maker, name="Max")
    await add_principal(world.service, kind="service", name="nightly-bot")
    with tai42_app.bound(_install(monkeypatch, world)):
        yield world
    everyone = [world.admin, world.second_admin, world.maker, world.service, DEPLOYMENT_PRINCIPAL]
    await execute_store_sql("DELETE FROM principal_ends WHERE principal = ANY(%s)", (everyone,))
    await execute_store_sql("DELETE FROM owner_transfers WHERE former_owner = ANY(%s)", (everyone,))
    await execute_store_sql("DELETE FROM sessions WHERE owner = ANY(%s)", (everyone,))
    await execute_store_sql("DELETE FROM access_control_policies WHERE user_id = ANY(%s)", (everyone,))
    await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = ANY(%s)", (everyone,))


def gadget(owner: str, *, shared: bool = False, runs_as: str | None = None) -> Gadget:
    """A gadget of ``owner``'s, private or shared with everyone, firing as ``runs_as`` where given."""
    fields: dict[str, Any] = {"owner": owner, "runs_as": runs_as, "runs_as_fingerprint": "fp" if runs_as else None}
    if shared:
        fields |= {"visibility": "shared", "shared_with": "*"}
    return Gadget(**fields)


def link(owner: str, *, shared: bool = False, state: str = "ok") -> Link:
    """A connection of ``owner``'s, private or the deployment's shared one."""
    if shared:
        return Link(owner=owner, visibility="shared", shared_with="*", state=state)
    return Link(owner=owner, state=state)


__all__ = [
    "ActsWorld",
    "Keepsake",
    "acting_as",
    "acts_world",
    "add_deployment_principal",
    "add_principal",
    "add_session",
    "column",
    "disable_the_maker",
    "gadget",
    "held_at_the_pass_s_lock",
    "interleave",
    "lapse_ends",
    "link",
]
