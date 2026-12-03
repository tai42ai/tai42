"""A configuration's write and a lowering of a stored file it names, raced on a REAL Postgres.

A principal's policy write takes the principal guard, then the file's record; the owner's
lowering takes the owner's standing, a share of the same guard, then the record. Raced, exactly
one of the two is refused and neither meets a deadlock. A restore of several roles holds every
file they name in one hold through its commit, answering each role. OPT-IN: set
``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres; the
baseline migration is applied first.
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, LiteralString

import pytest
from psycopg.errors import DeadlockDetected
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import apply_migrations, component_store_settings
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.versioning.backup as versioning_backup
import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.access_control import management, policy_version
from tai42_skeleton.access_control.principals_mixin import _PrincipalGuard
from tai42_skeleton.access_control.store import PostgresAccessControlStore
from tai42_skeleton.db import SKELETON_COMPONENT, skeleton_entry
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.ownership.standing import owned_write
from tai42_skeleton.storage import ownership as stored_file_ownership_module
from tai42_skeleton.storage.ownership import (
    FILE_KIND,
    HeldStoredFileRecords,
    PostgresStoredFileOwnership,
    StoredFileOwnership,
)
from tai42_skeleton.storage.stored_files import replace_stored_file_record
from tai42_skeleton.versioning.backup import import_versioned_documents

from .._fakes.configuration_race import lowering_reads_the_configurations
from .._fakes.ownership_check import set_ownership_gate

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"
# Long enough that a lock wait is told apart from scheduling noise.
HOLD_SECONDS = 0.5
RACES = 12
_T0 = "2024-01-01T00:00:00+00:00"


async def _exec(sql: LiteralString, params: tuple = ()) -> None:
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)


class _RecordedHolds(PostgresStoredFileOwnership):
    """The Postgres records store, recording the ids of each ``held`` block."""

    def __init__(self) -> None:
        super().__init__()
        self.holds: list[list[str]] = []

    def held(self, resource_ids: Collection[str]) -> AbstractAsyncContextManager[HeldStoredFileRecords]:
        self.holds.append(sorted(resource_ids))
        return super().held(resource_ids)


async def _no_policy_bump() -> None:
    return None


@pytest.fixture
async def records(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_RecordedHolds]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres configuration holds are opt-in: set {_OPT_IN_ENV}=1 and the TAI_DATABASE_DEFAULT_PG_*"
        )
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    monkeypatch.setattr(versioning_backup, "client_ctx", client_ctx)
    monkeypatch.setattr(policy_version, "record_policy_change", _no_policy_bump)
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    set_ownership_gate(monkeypatch, enable=True)
    store = _RecordedHolds()
    monkeypatch.setattr(stored_file_ownership_module, "_STORE", store)
    with lowering_reads_the_configurations(monkeypatch):
        yield store
    await release_loop_bound_resources()


@pytest.fixture
def token() -> str:
    return uuid.uuid4().hex[:12]


@pytest.fixture
async def people(records: _RecordedHolds, token: str) -> AsyncIterator[tuple[str, str]]:
    """A file maker and a governed principal, each with a principal row; the governed one with a policy row."""
    maker, governed = f"maker_{token}", f"governed_{token}"
    store = PostgresAccessControlStore()
    await store.create_principal(maker, "human", maker, None)
    await store.create_principal(governed, "human", governed, None)
    await store.create_policy(governed, [], None, None)
    yield maker, governed
    await _exec("DELETE FROM access_control_policies WHERE user_id = ANY(%s)", ([maker, governed],))
    await _exec("DELETE FROM access_control_principals WHERE user_id = ANY(%s)", ([maker, governed],))
    await _exec("DELETE FROM stored_file_ownership WHERE resource_id LIKE %s", (f"{token}/%",))


def _everyone(maker: str) -> StoredFileOwnership:
    return StoredFileOwnership(owner=maker, visibility="shared", shared_with="*")


async def _shared_with_everyone(store: PostgresStoredFileOwnership, resource_id: str, maker: str) -> None:
    async with store.claim_or_hold(resource_id, _everyone(maker)) as claim:
        assert not claim.records


async def _policy_naming(governed: str, resource_id: str) -> None:
    body = await PostgresAccessControlStore().get_policy_body(governed)
    assert body is not None
    await management.restore_policy_body(governed, {**body, "condition": {"id": resource_id}})


async def _owner_unshares(resource_id: str, maker: str) -> None:
    as_read = _everyone(maker)
    async with owned_write(FILE_KIND, maker):
        await replace_stored_file_record(
            resource_id,
            as_read,
            as_read.model_copy(update={"visibility": "private", "shared_with": None}),
            act="unshare",
        )


@pytest.mark.parametrize("first", ["policy", "unshare"])
async def test_a_policy_write_and_the_owner_s_unshare_raced_end_with_one_refusal_and_no_deadlock(
    records: _RecordedHolds, people: tuple[str, str], token: str, first: str
) -> None:
    maker, governed = people
    for race in range(RACES):
        resource_id = f"{token}/{first}-{race}.txt"
        await _shared_with_everyone(records, resource_id, maker)
        acts = {"policy": _policy_naming(governed, resource_id), "unshare": _owner_unshares(resource_id, maker)}
        order = [first, "unshare" if first == "policy" else "policy"]
        outcomes = dict(
            zip(order, await asyncio.gather(*(acts[name] for name in order), return_exceptions=True), strict=True)
        )

        assert not any(isinstance(outcome, DeadlockDetected) for outcome in outcomes.values()), outcomes
        refused = {name: outcome for name, outcome in outcomes.items() if outcome is not None}
        assert len(refused) == 1, outcomes
        policy = await PostgresAccessControlStore().get_policy_body(governed)
        assert policy is not None
        file_record = await records.get(resource_id)
        assert file_record is not None
        if "policy" in refused:
            assert isinstance(refused["policy"], ValueError)
            assert str(refused["policy"]) == (
                f"principal {governed} names file {resource_id}, which is not shared with everyone"
            )
            assert file_record.shared_with is None
        else:
            assert isinstance(refused["unshare"], ConflictError)
            assert str(refused["unshare"]).startswith(f"file {resource_id} cannot be unshared — held by:")
            assert policy["condition"] == {"id": resource_id}
            assert file_record.shared_with == "*"
        await management.restore_policy_body(governed, {**policy, "condition": None})


async def test_an_unshare_started_while_a_policy_write_holds_the_file_waits_for_its_commit_and_is_refused(
    monkeypatch: pytest.MonkeyPatch, records: _RecordedHolds, people: tuple[str, str], token: str
) -> None:
    maker, governed = people
    resource_id = f"{token}/held.txt"
    await _shared_with_everyone(records, resource_id, maker)
    entered = asyncio.Event()
    restore = _PrincipalGuard.restore_policy_body

    async def slow_restore(self: _PrincipalGuard, user_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        entered.set()
        await asyncio.sleep(HOLD_SECONDS)
        return await restore(self, user_id, body)

    monkeypatch.setattr(_PrincipalGuard, "restore_policy_body", slow_restore)
    writing = asyncio.create_task(_policy_naming(governed, resource_id))
    await entered.wait()
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(ConflictError, match=f"^file {resource_id} cannot be unshared — held by:"):
        await _owner_unshares(resource_id, maker)

    assert loop.time() - started >= HOLD_SECONDS * 0.8
    await writing
    assert records.holds[-1] == [resource_id]


def _role_rows(doc_id: int, name: str, resource_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    body = {
        "name": name,
        "description": "",
        "base_tier": "viewer",
        "scopes": ["*"],
        "grants": {},
        "condition": {"id": resource_id},
    }
    document = {
        "id": doc_id,
        "kind": "role",
        "name": name,
        "active_version": 1,
        "is_active": True,
        "created_at": _T0,
        "ownership": None,
    }
    version = {"id": doc_id, "document_id": doc_id, "version": 1, "body": body, "tags": [], "created_at": _T0}
    return document, version


@pytest.fixture
async def role_ids(records: _RecordedHolds) -> AsyncIterator[list[int]]:
    """Three document ids far from any serial id, their rows removed after the test."""
    base = random.randint(10**12, 2 * 10**12)
    ids = [base, base + 1, base + 2]
    yield ids
    await _exec("DELETE FROM versioned_document_versions WHERE document_id = ANY(%s)", (ids,))
    await _exec("DELETE FROM versioned_documents WHERE id = ANY(%s)", (ids,))


async def test_a_restore_of_several_roles_holds_their_files_once_through_its_commit_and_answers_each_role(
    monkeypatch: pytest.MonkeyPatch,
    records: _RecordedHolds,
    people: tuple[str, str],
    token: str,
    role_ids: list[int],
) -> None:
    maker, _governed = people
    shared_a, shared_b, private = f"{token}/a.txt", f"{token}/b.txt", f"{token}/c.txt"
    await _shared_with_everyone(records, shared_a, maker)
    await _shared_with_everyone(records, shared_b, maker)
    async with records.claim_or_hold(private, StoredFileOwnership(owner=maker)):
        pass
    names = [f"a_{token}", f"b_{token}", f"c_{token}"]
    rows = [
        _role_rows(doc_id, name, resource_id)
        for doc_id, name, resource_id in zip(role_ids, names, [shared_a, shared_b, private], strict=True)
    ]

    entered = asyncio.Event()
    hold = versioning_backup.hold_files_shared_with_everyone_per_configuration

    @asynccontextmanager
    async def signalled(configurations: Any) -> AsyncIterator[dict[Any, str]]:
        async with hold(configurations) as refusals:
            entered.set()
            await asyncio.sleep(HOLD_SECONDS)
            yield refusals

    monkeypatch.setattr(versioning_backup, "hold_files_shared_with_everyone_per_configuration", signalled)
    records.holds.clear()
    payload = {"documents": [document for document, _ in rows], "versions": [version for _, version in rows]}
    restoring = asyncio.ensure_future(import_versioned_documents(payload))
    await entered.wait()

    with pytest.raises(ConflictError, match=f"^file {shared_a} cannot be unshared — held by:\n- role '{names[0]}'"):
        await _owner_unshares(shared_a, maker)

    report = await restoring
    assert report.errors == [
        f"role '{names[2]}': role {names[2]} names file {private}, which is not shared with everyone"
    ]
    assert records.holds[0] == sorted([shared_a, shared_b, private])
