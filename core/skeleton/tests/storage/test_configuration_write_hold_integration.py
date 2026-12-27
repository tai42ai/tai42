"""A configuration's write and a lowering of a stored file it names, raced on a REAL Postgres.

A principal's policy write takes the principal guard, then the file's record; the owner's
lowering takes the owner's standing, a share of the same guard, then the record. Raced, exactly
one of the two is refused and neither meets a deadlock; so are a policy write and the file's
delete, and a role assignment and the unshare of a file its role names. With access control off a
configuration's write holds the file's record the same. A restore of several roles holds every
file they name in one hold through its commit, answering each role. Every taker of the principal
guard's key waits on the guard's own pool, so as many guarded writes waiting as the pool holds leave
the skeleton pool to the holder's body: an assignment's role read, a file act's gather of the
configurations naming the file, a plain store read. Needs a live backend: set
``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres; the
baseline migration is applied first.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from psycopg.errors import DeadlockDetected
from tai42_contract.app import tai42_app
from tai42_contract.tools import ReferenceHolder, TemplateRef
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached
from tests._store_sql import advisory_lock_waiters, execute_store_sql, fetch_store_value

import tai42_skeleton.versioning.backup as versioning_backup
import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.access_control import management, policy_version
from tai42_skeleton.access_control.principal_lifecycle import create_principal
from tai42_skeleton.access_control.principals_mixin import PrincipalGuard
from tai42_skeleton.access_control.roles import apply_role
from tai42_skeleton.access_control.store import PostgresAccessControlStore
from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import CONFIGURATION_REFEREES
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.ownership.standing import owned_writes
from tai42_skeleton.storage import configuration_hold
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone
from tai42_skeleton.storage.ownership import (
    FILE_KIND,
    PostgresStoredFileOwnership,
    StoredFileOwnership,
)
from tai42_skeleton.storage.stored_files import delete_stored_file, replace_stored_file_record, write_stored_file
from tai42_skeleton.template import StoredObjectHeldError
from tai42_skeleton.template.store_writes import StoreWrites, WriteJudgment
from tai42_skeleton.versioning.backup import import_versioned_documents

from .._env_gated_tiers import require_real_pg
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.configuration_race import lowering_reads_the_configurations
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import FailingHolds, install_stored_file_ownership, recorded_holds
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration

# Long enough that a lock wait is told apart from scheduling noise.
HOLD_SECONDS = 0.5
RACES = 12
_T0 = "2024-01-01T00:00:00+00:00"


async def _no_policy_bump() -> None:
    return None


@pytest.fixture
async def records(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PostgresStoredFileOwnership]:
    require_real_pg("the configuration write holds")
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    monkeypatch.setattr(versioning_backup, "client_ctx", client_ctx)
    monkeypatch.setattr(policy_version, "record_policy_change", _no_policy_bump)
    reset_all_settings()
    await apply_platform_chains()
    set_ownership_gate(monkeypatch, enable=True)
    app = instance.build_app()
    monkeypatch.setattr(app._storage_registry, "_provider", InMemoryBytesStorage())
    monkeypatch.setattr(app, "_resource_manager_cache", None)
    store = install_stored_file_ownership(monkeypatch, PostgresStoredFileOwnership())
    with tai42_app.bound(app), lowering_reads_the_configurations(monkeypatch):
        yield store


@pytest.fixture
def holds(monkeypatch: pytest.MonkeyPatch, records: PostgresStoredFileOwnership) -> list[list[str]]:
    """The ids of each hold of the records, sorted, one entry per hold."""
    return recorded_holds(monkeypatch, records)


@pytest.fixture
def token() -> str:
    return uuid.uuid4().hex[:12]


@pytest.fixture
async def people(records: PostgresStoredFileOwnership, token: str) -> AsyncIterator[tuple[str, str]]:
    """A file maker and a governed principal, each with a principal row; the governed one with a policy row."""
    maker, governed = f"maker_{token}", f"governed_{token}"
    for user_id in (maker, governed):
        await execute_store_sql(
            "INSERT INTO access_control_principals (user_id, kind, display_name) VALUES (%s, 'human', %s)",
            (user_id, user_id),
        )
    await PostgresAccessControlStore().create_policy(governed, [], None, None)
    yield maker, governed
    await execute_store_sql("DELETE FROM access_control_policies WHERE user_id = ANY(%s)", ([maker, governed],))
    await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = ANY(%s)", ([maker, governed],))
    await execute_store_sql("DELETE FROM stored_file_ownership WHERE resource_id LIKE %s", (f"{token}/%",))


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
    async with owned_writes(FILE_KIND, [maker]):
        await replace_stored_file_record(
            resource_id,
            as_read,
            as_read.model_copy(update={"visibility": "private", "shared_with": None}),
            act="unshare",
        )


@pytest.mark.parametrize("first", ["policy", "unshare"])
async def test_a_policy_write_and_the_owner_s_unshare_raced_end_with_one_refusal_and_no_deadlock(
    records: PostgresStoredFileOwnership, people: tuple[str, str], token: str, first: str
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
    monkeypatch: pytest.MonkeyPatch,
    records: PostgresStoredFileOwnership,
    holds: list[list[str]],
    people: tuple[str, str],
    token: str,
) -> None:
    maker, governed = people
    resource_id = f"{token}/held.txt"
    await _shared_with_everyone(records, resource_id, maker)
    entered = asyncio.Event()
    restore = PrincipalGuard.restore_policy_body

    async def slow_restore(self: PrincipalGuard, user_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        entered.set()
        await asyncio.sleep(HOLD_SECONDS)
        return await restore(self, user_id, body)

    monkeypatch.setattr(PrincipalGuard, "restore_policy_body", slow_restore)
    writing = asyncio.create_task(_policy_naming(governed, resource_id))
    await wait_reached(entered, "the policy write's hold")
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(ConflictError, match=f"^file {resource_id} cannot be unshared — held by:"):
        await _owner_unshares(resource_id, maker)

    assert loop.time() - started >= HOLD_SECONDS * 0.8
    await writing
    assert holds[-1] == [resource_id]


def _role_rows(archived_id: int, name: str, resource_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    body = {
        "name": name,
        "description": "",
        "base_tier": "viewer",
        "scopes": ["*"],
        "grants": {},
        "condition": {"id": resource_id},
    }
    document = {
        "id": archived_id,
        "kind": "role",
        "name": name,
        "active_version": 1,
        "is_active": True,
        "created_at": _T0,
        "ownership": None,
    }
    version = {
        "id": archived_id,
        "document_id": archived_id,
        "version": 1,
        "body": body,
        "tags": [],
        "created_at": _T0,
    }
    return document, version


async def _delete_roles(token: str) -> None:
    """Delete the role documents whose names end in ``token``, their versions with them."""
    await execute_store_sql(
        "DELETE FROM versioned_documents WHERE kind = 'role' AND name LIKE %s ESCAPE '!'", (f"%!_{token}",)
    )


@pytest.fixture
async def roles_removed(records: PostgresStoredFileOwnership, token: str) -> AsyncIterator[None]:
    yield
    await _delete_roles(token)


@pytest.mark.usefixtures("roles_removed")
async def test_a_restore_of_several_roles_holds_their_files_once_through_its_commit_and_answers_each_role(
    monkeypatch: pytest.MonkeyPatch,
    records: PostgresStoredFileOwnership,
    holds: list[list[str]],
    people: tuple[str, str],
    token: str,
) -> None:
    maker, _governed = people
    shared_a, shared_b, private = f"{token}/a.txt", f"{token}/b.txt", f"{token}/c.txt"
    await _shared_with_everyone(records, shared_a, maker)
    await _shared_with_everyone(records, shared_b, maker)
    async with records.claim_or_hold(private, StoredFileOwnership(owner=maker)):
        pass
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    for resource_id in (shared_a, shared_b, private):
        provider.put(resource_id, b".")
    names = [f"a_{token}", f"b_{token}", f"c_{token}"]
    rows = [
        _role_rows(archived_id, name, resource_id)
        for archived_id, (name, resource_id) in enumerate(zip(names, [shared_a, shared_b, private], strict=True))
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
    holds.clear()
    payload = {"documents": [document for document, _ in rows], "versions": [version for _, version in rows]}
    restoring = asyncio.ensure_future(import_versioned_documents(payload))
    await wait_reached(entered, "the restore's hold")

    with pytest.raises(ConflictError, match=f"^file {shared_a} cannot be unshared — held by:\n- role '{names[0]}'"):
        await _owner_unshares(shared_a, maker)

    report = await restoring
    assert report.errors == [
        f"role '{names[2]}': role {names[2]} names file {private}, which is not shared with everyone"
    ]
    assert holds[0] == sorted([shared_a, shared_b, private])


# -- a delete raced by a configuration's write naming the file ----------------------------------


async def _configuration_holders() -> dict[str, list[ReferenceHolder]]:
    held: dict[str, list[ReferenceHolder]] = {}
    for referee in CONFIGURATION_REFEREES:
        for resource_id, holders in (await referee()).items():
            held.setdefault(resource_id, []).extend(holders)
    return held


async def _reaching_none(
    _roots: frozenset[str], ids: frozenset[str], _unread: frozenset[str]
) -> dict[str, frozenset[str]]:
    return dict.fromkeys(ids, frozenset())


async def _held_through_no_store(_ids: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {}


async def _refusing_no_write() -> list[ReferenceHolder]:
    return []


async def _no_write_referee(_path: str, _content: str | bytes) -> WriteJudgment:
    return _refusing_no_write


def _store_writes(objects: InMemoryBytesStorage, held_templates) -> StoreWrites:
    """The store writes over ``objects``, every delete's holders read from ``held_templates``."""
    return StoreWrites(
        lambda: objects,
        held_templates=held_templates,
        roots_reaching_each=_reaching_none,
        held_through_store=_held_through_no_store,
        write_referee=_no_write_referee,
        evict_id=lambda _path: None,
        evict_dir=lambda _path: None,
    )


@pytest.fixture
def objects() -> InMemoryBytesStorage:
    return InMemoryBytesStorage()


async def _deletes(objects: InMemoryBytesStorage, resource_id: str, maker: str) -> None:
    """The maker's delete of ``resource_id``, its holders read from the configuration referees."""
    writes = _store_writes(objects, _configuration_holders)
    with bound_caller_identity(maker):
        await delete_stored_file(resource_id, lambda standing: writes.delete_object(resource_id, standing=standing))


@pytest.mark.parametrize("first", ["policy", "delete"])
async def test_a_policy_write_and_the_file_s_delete_raced_end_with_one_refusal_and_no_deadlock(
    records: PostgresStoredFileOwnership, people: tuple[str, str], token: str, objects: InMemoryBytesStorage, first: str
) -> None:
    maker, governed = people
    for race in range(RACES):
        resource_id = f"{token}/{first}-{race}.txt"
        await _shared_with_everyone(records, resource_id, maker)
        objects.put(resource_id, b".")
        acts = {"policy": _policy_naming(governed, resource_id), "delete": _deletes(objects, resource_id, maker)}
        order = [first, "delete" if first == "policy" else "policy"]
        outcomes = dict(
            zip(order, await asyncio.gather(*(acts[name] for name in order), return_exceptions=True), strict=True)
        )

        assert not any(isinstance(outcome, DeadlockDetected) for outcome in outcomes.values()), outcomes
        refused = {name: outcome for name, outcome in outcomes.items() if outcome is not None}
        assert len(refused) == 1, outcomes
        policy = await PostgresAccessControlStore().get_policy_body(governed)
        assert policy is not None
        if "policy" in refused:
            assert isinstance(refused["policy"], ValueError)
            assert str(refused["policy"]) == f"stored id {resource_id!r} at condition is not a stored template"
            assert await records.get(resource_id) is None
            assert resource_id not in objects.items
        else:
            assert isinstance(refused["delete"], StoredObjectHeldError)
            assert str(refused["delete"]) == (
                f"file {resource_id} cannot be deleted\nprincipal '{governed}' names '{resource_id}' at condition"
            )
            assert policy["condition"] == {"id": resource_id}
            assert await records.get(resource_id) is not None
            assert resource_id in objects.items
            await management.restore_policy_body(governed, {**policy, "condition": None})


# -- with access control off ---------------------------------------------------------------------


async def test_with_access_control_off_an_unshare_started_while_a_policy_write_holds_the_file_waits_and_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    records: PostgresStoredFileOwnership,
    holds: list[list[str]],
    people: tuple[str, str],
    token: str,
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    maker, governed = people
    resource_id = f"{token}/held-off.txt"
    await _shared_with_everyone(records, resource_id, maker)
    entered = asyncio.Event()
    restore = PrincipalGuard.restore_policy_body

    async def slow_restore(self: PrincipalGuard, user_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        entered.set()
        await asyncio.sleep(HOLD_SECONDS)
        return await restore(self, user_id, body)

    monkeypatch.setattr(PrincipalGuard, "restore_policy_body", slow_restore)
    writing = asyncio.create_task(_policy_naming(governed, resource_id))
    await wait_reached(entered, "the policy write's hold")
    held = await fetch_store_value(
        "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
        "WHERE c.relname = 'stored_file_ownership' AND l.mode = 'RowShareLock'"
    )
    assert isinstance(held, int)
    assert held >= 1
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(ConflictError, match=f"^file {resource_id} cannot be unshared — held by:"):
        await _owner_unshares(resource_id, maker)

    assert loop.time() - started >= HOLD_SECONDS * 0.8
    await writing
    assert holds[-1] == [resource_id]


async def _owner_shares_with_named(resource_id: str, maker: str) -> None:
    as_read = _everyone(maker)
    async with owned_writes(FILE_KIND, [maker]):
        await replace_stored_file_record(
            resource_id, as_read, as_read.model_copy(update={"shared_with": ["bob"]}), act="share"
        )


async def _owner_edits(resource_id: str) -> None:
    async def write() -> None:
        return None

    async def remove() -> None:
        return None

    await write_stored_file(resource_id, write, remove)


@pytest.mark.usefixtures("roles_removed")
@pytest.mark.parametrize("kind", ["principal", "role"])
async def test_with_access_control_off_a_configuration_naming_the_file_holds_it_until_it_no_longer_names_it(
    monkeypatch: pytest.MonkeyPatch,
    records: PostgresStoredFileOwnership,
    people: tuple[str, str],
    token: str,
    objects: InMemoryBytesStorage,
    kind: str,
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    maker, governed = people
    resource_id = f"{token}/off.txt"
    await _shared_with_everyone(records, resource_id, maker)
    objects.put(resource_id, b".")
    if kind == "principal":
        await _policy_naming(governed, resource_id)
        holder = f"principal '{governed}' names '{resource_id}' at condition"
    else:
        document, version = _role_rows(1, f"r_{token}", resource_id)
        report = await import_versioned_documents({"documents": [document], "versions": [version]})
        assert report.errors == []
        holder = f"role 'r_{token}' names '{resource_id}' at condition"

    acts = {
        "edited": lambda: _owner_edits(resource_id),
        "unshared": lambda: _owner_unshares(resource_id, maker),
        "shared with named principals": lambda: _owner_shares_with_named(resource_id, maker),
    }
    for verb, act in acts.items():
        with pytest.raises(ConflictError) as refused:
            await act()
        assert str(refused.value) == (
            f"file {resource_id} cannot be {verb} — held by:\n- {holder}\nchange those configurations first"
        )
    with pytest.raises(StoredObjectHeldError) as held:
        await _deletes(objects, resource_id, maker)
    assert str(held.value) == f"file {resource_id} cannot be deleted\n{holder}"
    assert await records.get(resource_id) == _everyone(maker)

    if kind == "principal":
        policy = await PostgresAccessControlStore().get_policy_body(governed)
        assert policy is not None
        await management.restore_policy_body(governed, {**policy, "condition": None})
    else:
        await _delete_roles(token)
    await _owner_edits(resource_id)
    await _owner_unshares(resource_id, maker)
    await _deletes(objects, resource_id, maker)
    assert await records.get(resource_id) is None


async def test_with_access_control_off_a_configuration_naming_the_own_private_file_holds_it_and_a_shared_one(
    monkeypatch: pytest.MonkeyPatch,
    records: PostgresStoredFileOwnership,
    holds: list[list[str]],
    people: tuple[str, str],
    token: str,
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    maker, _governed = people
    own, everyone = f"{token}/own.txt", f"{token}/everyone.txt"
    async with records.claim_or_hold(own, StoredFileOwnership(owner=maker)) as claim:
        assert not claim.records
    await _shared_with_everyone(records, everyone, maker)
    refs = [
        ("setting A", [TemplateRef(id=own, site="value")]),
        ("setting B", [TemplateRef(id=everyone, site="value")]),
    ]

    holds_before = len(holds)
    async with hold_files_shared_with_everyone(refs, LookupError):
        unshare = asyncio.create_task(_owner_unshares(everyone, maker))
        await asyncio.sleep(HOLD_SECONDS)
        assert not unshare.done()

    await unshare
    assert holds[holds_before] == sorted([own, everyone])
    unshared = await records.get(everyone)
    assert unshared is not None
    assert unshared.visibility == "private"
    assert await records.get(own) == StoredFileOwnership(owner=maker)


# -- a role assignment raced by the unshare of a file the role names -----------------------------


@pytest.fixture
async def assigned_policy_history(people: tuple[str, str]) -> AsyncIterator[None]:
    yield
    _maker, governed = people
    await execute_store_sql(
        "DELETE FROM versioned_document_versions WHERE document_id IN "
        "(SELECT id FROM versioned_documents WHERE kind = 'ac_policy' AND name = %s)",
        (governed,),
    )
    await execute_store_sql("DELETE FROM versioned_documents WHERE kind = 'ac_policy' AND name = %s", (governed,))


@pytest.mark.usefixtures("assigned_policy_history", "roles_removed")
@pytest.mark.parametrize("first", ["assign", "unshare"])
async def test_an_assignment_and_the_unshare_of_a_file_its_role_names_raced_refuse_the_unshare_with_no_deadlock(
    records: PostgresStoredFileOwnership, people: tuple[str, str], token: str, first: str
) -> None:
    maker, governed = people
    resource_id = f"{token}/assigned-{first}.txt"
    await _shared_with_everyone(records, resource_id, maker)
    role = f"r_{token}"
    document, version = _role_rows(1, role, resource_id)
    report = await import_versioned_documents({"documents": [document], "versions": [version]})
    assert report.errors == []
    for _race in range(RACES):
        acts = {"assign": apply_role(governed, role), "unshare": _owner_unshares(resource_id, maker)}
        order = [first, "unshare" if first == "assign" else "assign"]
        outcomes = dict(
            zip(order, await asyncio.gather(*(acts[name] for name in order), return_exceptions=True), strict=True)
        )

        assert not any(isinstance(outcome, DeadlockDetected) for outcome in outcomes.values()), outcomes
        assert outcomes["assign"] is None, outcomes
        assert isinstance(outcomes["unshare"], ConflictError), outcomes
        assert str(outcomes["unshare"]).startswith(f"file {resource_id} cannot be unshared — held by:")
        policy = await PostgresAccessControlStore().get_policy_body(governed)
        assert policy is not None
        assert policy["condition"] == {"id": resource_id}
        assert await records.get(resource_id) == _everyone(maker)


# -- a principal's create whose records connection is lost at the hold's exit ---------------------


@pytest.mark.usefixtures("assigned_policy_history", "roles_removed")
async def test_a_create_whose_records_connection_is_lost_at_the_hold_s_exit_is_answered_and_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    records: PostgresStoredFileOwnership,
    people: tuple[str, str],
    token: str,
) -> None:
    maker, _governed = people
    resource_id = f"{token}/created.txt"
    await _shared_with_everyone(records, resource_id, maker)
    role = f"r_{token}"
    document, version = _role_rows(1, role, resource_id)
    assert (await import_versioned_documents({"documents": [document], "versions": [version]})).errors == []
    install_stored_file_ownership(monkeypatch, FailingHolds(PostgresStoredFileOwnership(), "exit"))
    changes: list[bool] = []

    async def record_change() -> None:
        changes.append(True)

    monkeypatch.setattr(policy_version, "record_policy_change", record_change)
    created = f"created_{token}"
    try:
        principal = await create_principal(created, kind="human", display_name=created, created_by=maker, role=role)

        assert principal["user_id"] == created
        assert FailingHolds.EXIT_ERROR in caplog.text
        store = PostgresAccessControlStore()
        assert await store.get_principal(created) is not None
        policy = await store.get_policy_body(created)
        assert policy is not None
        assert policy["condition"] == {"id": resource_id}
        assert changes == [True]
    finally:
        await execute_store_sql("DELETE FROM access_control_policies WHERE user_id = %s", (created,))
        await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = %s", (created,))
        await execute_store_sql("DELETE FROM versioned_documents WHERE kind = 'ac_policy' AND name = %s", (created,))


# -- the principal guard's takers on a small pool, and the bodies they wait on ----------------------

# Longer than a guarded write takes to reach the key's queue, so the writers wait while the body reads.
ARRIVAL_SECONDS = 0.5


@pytest.fixture
def pool_size(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> int:
    """The size of every pool of the database: the test's indirect ``pool_size``, 3 when it gives none."""
    size: int = getattr(request, "param", 3)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_MAX_CONNECTIONS", str(size))
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_MIN_CONNECTIONS", "1")
    reset_all_settings()
    return size


async def _role_naming(token: str, resource_id: str) -> str:
    role = f"r_{token}"
    document, version = _role_rows(1, role, resource_id)
    assert (await import_versioned_documents({"documents": [document], "versions": [version]})).errors == []
    return role


async def _advisory_lock_waiters_are(count: int) -> None:
    async def queued() -> bool:
        return await advisory_lock_waiters() == count

    await poll_until(queued)


async def _guard_connection_waiters_are(store: PostgresAccessControlStore, count: int) -> None:
    pool = await store._guard_pool()
    await poll_until(lambda: pool.get_stats()["requests_waiting"] == count)


async def _guarded_writes_wait(pool_size: int) -> None:
    """Every guarded write started at a file act's gather waits: all but one on the guard's lock, behind the
    act's share, and the last for a connection, the pool's others being taken."""
    await _advisory_lock_waiters_are(pool_size - 1)
    await _guard_connection_waiters_are(PostgresAccessControlStore(), 1)


def _guarded_writes(governed: str, body: dict[str, Any], count: int) -> list[asyncio.Task[Any]]:
    """``count`` guarded policy writes of ``governed``, each started now and waiting on the principal guard."""
    return [
        asyncio.ensure_future(management.restore_policy_body(governed, {**body, "condition": None}))
        for _ in range(count)
    ]


async def _governed_body(governed: str) -> dict[str, Any]:
    body = await PostgresAccessControlStore().get_policy_body(governed)
    assert body is not None
    return body


@pytest.mark.parametrize("pool_size", [1], indirect=True)
@pytest.mark.usefixtures("pool_size", "assigned_policy_history", "roles_removed")
async def test_with_one_connection_an_assignment_of_a_role_naming_a_file_completes(
    records: PostgresStoredFileOwnership, people: tuple[str, str], token: str
) -> None:
    maker, governed = people
    resource_id = f"{token}/one.txt"
    await _shared_with_everyone(records, resource_id, maker)
    role = await _role_naming(token, resource_id)

    await asyncio.wait_for(apply_role(governed, role), WAIT_TIMEOUT_S)

    assert (await _governed_body(governed))["condition"] == {"id": resource_id}


@pytest.mark.usefixtures("pool_size", "assigned_policy_history", "roles_removed")
async def test_as_many_assignments_as_the_pool_holds_all_complete(
    records: PostgresStoredFileOwnership, people: tuple[str, str], token: str, pool_size: int
) -> None:
    maker, governed = people
    resource_id = f"{token}/many.txt"
    await _shared_with_everyone(records, resource_id, maker)
    role = await _role_naming(token, resource_id)

    outcomes = await asyncio.wait_for(
        asyncio.gather(*(apply_role(governed, role) for _ in range(pool_size)), return_exceptions=True),
        WAIT_TIMEOUT_S,
    )

    assert outcomes == [None] * pool_size
    assert (await _governed_body(governed))["condition"] == {"id": resource_id}


@pytest.mark.usefixtures("pool_size")
async def test_a_delete_whose_gather_runs_while_guarded_writes_arrive_deletes_and_every_write_completes(
    records: PostgresStoredFileOwnership,
    people: tuple[str, str],
    token: str,
    objects: InMemoryBytesStorage,
    pool_size: int,
) -> None:
    maker, governed = people
    resource_id = f"{token}/deleted.txt"
    await _shared_with_everyone(records, resource_id, maker)
    objects.put(resource_id, b".")
    body = await _governed_body(governed)
    writers: list[asyncio.Task[Any]] = []

    async def held_templates() -> dict[str, list[ReferenceHolder]]:
        writers.extend(_guarded_writes(governed, body, pool_size))
        await _guarded_writes_wait(pool_size)
        return await _configuration_holders()

    writes = _store_writes(objects, held_templates)
    with bound_caller_identity(maker):
        await asyncio.wait_for(
            delete_stored_file(resource_id, lambda standing: writes.delete_object(resource_id, standing=standing)),
            WAIT_TIMEOUT_S,
        )

    written = await asyncio.wait_for(asyncio.gather(*writers, return_exceptions=True), WAIT_TIMEOUT_S)
    assert all(isinstance(outcome, dict) for outcome in written), written
    assert await records.get(resource_id) is None


@pytest.fixture
def writes_arrive_at_the_gather(
    monkeypatch: pytest.MonkeyPatch, people: tuple[str, str], pool_size: int
) -> list[asyncio.Task[Any]]:
    """Guarded writes of the governed principal, as many as the pool holds, started at a file act's gather."""
    _maker, governed = people
    original = configuration_hold._configuration_holders
    writers: list[asyncio.Task[Any]] = []

    async def holders(resource_id: str) -> list[ReferenceHolder]:
        writers.extend(_guarded_writes(governed, await _governed_body(governed), pool_size))
        await _guarded_writes_wait(pool_size)
        return await original(resource_id)

    monkeypatch.setattr(configuration_hold, "_configuration_holders", holders)
    return writers


@pytest.mark.parametrize("act", ["edit", "unshare"])
@pytest.mark.usefixtures("pool_size")
async def test_a_file_act_whose_gather_runs_while_guarded_writes_arrive_completes_and_every_write_completes(
    records: PostgresStoredFileOwnership,
    people: tuple[str, str],
    token: str,
    writes_arrive_at_the_gather: list[asyncio.Task[Any]],
    act: str,
) -> None:
    maker, _governed = people
    resource_id = f"{token}/{act}.txt"
    await _shared_with_everyone(records, resource_id, maker)
    acts: dict[str, Callable[[], Awaitable[None]]] = {
        "edit": lambda: _owner_edits(resource_id),
        "unshare": lambda: _owner_unshares(resource_id, maker),
    }

    with bound_caller_identity(maker):
        await asyncio.wait_for(acts[act](), WAIT_TIMEOUT_S)

    written = await asyncio.wait_for(
        asyncio.gather(*writes_arrive_at_the_gather, return_exceptions=True), WAIT_TIMEOUT_S
    )
    assert written
    assert all(isinstance(outcome, dict) for outcome in written), written
    record = await records.get(resource_id)
    assert record is not None
    assert record.shared_with == ("*" if act == "edit" else None)


@pytest.mark.parametrize("pool_size", [1], indirect=True)
@pytest.mark.usefixtures("pool_size")
async def test_with_one_connection_a_store_read_completes_while_two_guard_takers_queue(
    records: PostgresStoredFileOwnership, people: tuple[str, str]
) -> None:
    maker, _governed = people
    store = PostgresAccessControlStore()
    holding, release = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with store.principal_guard_txn():
            holding.set()
            await park_until(release)

    async def queued() -> None:
        async with store.principal_guard_txn():
            pass

    first = asyncio.ensure_future(holder())
    await asyncio.wait_for(holding.wait(), WAIT_TIMEOUT_S)
    second = asyncio.ensure_future(queued())
    await _guard_connection_waiters_are(store, 1)

    row = await asyncio.wait_for(store.get_principal(maker), WAIT_TIMEOUT_S)

    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), WAIT_TIMEOUT_S)
    assert row is not None
    assert row["user_id"] == maker


@pytest.mark.usefixtures("pool_size")
async def test_the_first_principal_s_insert_raced_with_a_guard_taker_both_complete(
    records: PostgresStoredFileOwnership, people: tuple[str, str], token: str
) -> None:
    store = PostgresAccessControlStore()
    holding, release = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with store.principal_guard_txn():
            holding.set()
            await park_until(release)

    first = asyncio.ensure_future(holder())
    await asyncio.wait_for(holding.wait(), WAIT_TIMEOUT_S)
    inserting = asyncio.ensure_future(store.create_first_principal(f"first_{token}", "human", "first"))
    await asyncio.sleep(ARRIVAL_SECONDS)
    waited = not inserting.done()
    release.set()

    _, inserted = await asyncio.wait_for(asyncio.gather(first, inserting), WAIT_TIMEOUT_S)
    assert waited
    # The suite's people exist already, so the first principal's insert answers that one exists.
    assert inserted is None


@pytest.mark.usefixtures("pool_size")
async def test_more_takers_than_the_pool_holds_each_get_the_key_in_arrival_order(
    records: PostgresStoredFileOwnership, people: tuple[str, str], pool_size: int
) -> None:
    store = PostgresAccessControlStore()
    entered: list[int] = []
    release = [asyncio.Event() for _ in range(pool_size + 1)]

    async def taker(index: int) -> None:
        async with store.principal_guard_txn():
            entered.append(index)
            await park_until(release[index])

    # The first taker holds the key; each next one holds a connection and queues on the key, and the
    # last one, with every connection held, queues for a connection.
    tasks = [asyncio.ensure_future(taker(0))]
    await poll_until(lambda: entered == [0])
    for index in range(1, pool_size):
        tasks.append(asyncio.ensure_future(taker(index)))
        await _advisory_lock_waiters_are(index)
    tasks.append(asyncio.ensure_future(taker(pool_size)))
    await _guard_connection_waiters_are(store, 1)

    for index in range(pool_size):
        release[index].set()
        await poll_until(lambda index=index: entered == list(range(index + 2)))
    release[pool_size].set()
    await asyncio.wait_for(asyncio.gather(*tasks), WAIT_TIMEOUT_S)
    assert entered == list(range(pool_size + 1))


@pytest.mark.parametrize("pool_size", [1], indirect=True)
@pytest.mark.usefixtures("pool_size")
async def test_a_guarded_body_that_raises_rolls_back_and_frees_its_connection(
    records: PostgresStoredFileOwnership, people: tuple[str, str], token: str
) -> None:
    store = PostgresAccessControlStore()
    _maker, governed = people

    async def disable_then_fail() -> None:
        async with store.principal_guard_txn() as guard:
            await guard.set_disabled(governed, True)
            raise RuntimeError("the body failed")

    with pytest.raises(RuntimeError, match="the body failed"):
        await disable_then_fail()

    async with asyncio.timeout(WAIT_TIMEOUT_S), store.principal_guard_txn() as guard:
        row = await guard.read(governed)
    assert row is not None
    assert row["disabled"] is False


@pytest.mark.parametrize("pool_size", [2], indirect=True)
@pytest.mark.usefixtures("pool_size")
async def test_a_taker_cancelled_while_it_waits_for_the_key_frees_its_connection(
    records: PostgresStoredFileOwnership, people: tuple[str, str]
) -> None:
    store = PostgresAccessControlStore()
    holding, release = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with store.principal_guard_txn():
            holding.set()
            await park_until(release)

    async def waiter() -> None:
        async with store.principal_guard_txn():
            pass

    first = asyncio.ensure_future(holder())
    await asyncio.wait_for(holding.wait(), WAIT_TIMEOUT_S)
    cancelled = asyncio.ensure_future(waiter())
    await _advisory_lock_waiters_are(1)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    release.set()
    await asyncio.wait_for(first, WAIT_TIMEOUT_S)

    # Both connections of the pool are free again: two takers hold the pool at once.
    both, release_both = asyncio.Event(), asyncio.Event()
    entered: list[bool] = []

    async def share() -> None:
        async with store.shared_guard_txn(()):
            entered.append(True)
            if len(entered) == 2:
                both.set()
            await park_until(release_both)

    pair = [asyncio.ensure_future(share()) for _ in range(2)]
    await asyncio.wait_for(both.wait(), WAIT_TIMEOUT_S)
    release_both.set()
    await asyncio.wait_for(asyncio.gather(*pair), WAIT_TIMEOUT_S)
