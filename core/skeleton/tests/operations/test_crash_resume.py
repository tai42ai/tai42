"""The crash-resume seam: persisted arguments + the generic ``crash_resume`` flag on the
record, and the re-dispatch branch in the liveness→``lost`` reconciler.

A run whose record carries the flag is re-dispatched from scratch when its supervisor
dies; every un-flagged run is marked a quiet ``lost``, byte-for-byte.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tai42_contract.doors import MissingDoorContextError
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_kit.clients.testing import client_ctx_yielding

import tai42_skeleton.operations.tool_runs as ops
from tai42_skeleton.operations.tool_runs import ToolRunStore, _reconcile_lost_with_liveness
from tai42_skeleton.operations.tool_runs import reconcile as reconcile_mod
from tai42_skeleton.routers.tool_runs_settings import ToolRunsSettings
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.utils.finite_json import NonFiniteNumberError

from .._fakes.tool_runs_redis import FakeRedis

# A fire's ambient subject: the ``door="hook"`` context an inline fire runs under, persisted on a
# crash-resume record so the re-drive replays under the same subject.
_CANDIDATES = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA"})
_STATE_CONTEXT = StateContext(door="hook", candidates=_CANDIDATES, thread=None, actor="svc-key")


@pytest.fixture
def wired(monkeypatch):
    fake = FakeRedis()
    settings = ToolRunsSettings()

    monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(ops, "tool_runs_settings", lambda: settings)
    monkeypatch.setattr(ops, "_now", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    store = ToolRunStore(settings.key_prefix)
    yield store, fake, settings
    for task in list(ops._SUPERVISORS):
        task.cancel()


async def test_create_run_persists_arguments_and_flag_when_crash_resume(wired) -> None:
    store, fake, settings = wired
    await store.create_run(
        fake,
        "r1",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=settings.result_ttl_seconds,
        liveness_ttl_seconds=settings.liveness_ttl_seconds,
        recent_runs_limit=settings.recent_runs_limit,
        principal="u1",
        arguments={"x": 1},
        extras={"warm": "y"},
        state_context=_STATE_CONTEXT,
        crash_resume=True,
    )
    record = await store.get_run(fake, "r1")
    assert record is not None
    assert record["crash_resume"] == "1"
    assert json.loads(record["arguments"]) == {"x": 1}
    assert json.loads(record["extras"]) == {"warm": "y"}
    assert json.loads(record["state_context"]) == _STATE_CONTEXT.model_dump(mode="json")


async def test_create_run_refuses_a_crash_resume_run_with_no_door_context(wired) -> None:
    # A crash-resume run's re-drive deposits the context its fire ran under; with none it would run
    # under the reconciling reader's, so the record is refused before anything is written.
    store, fake, settings = wired
    with pytest.raises(MissingDoorContextError):
        await store.create_run(
            fake,
            "r1n",
            "alpha",
            "2026-01-01T00:00:00",
            1.0,
            result_ttl_seconds=settings.result_ttl_seconds,
            liveness_ttl_seconds=settings.liveness_ttl_seconds,
            recent_runs_limit=settings.recent_runs_limit,
            principal="u1",
            arguments={"x": 1},
            state_context=None,
            crash_resume=True,
        )
    assert await store.get_run(fake, "r1n") is None


async def test_crash_resume_re_drive_passes_the_recorded_extras(wired, monkeypatch) -> None:
    # A warm-started run re-driven WITHOUT its extras would re-run the work its author pre-filled; the
    # re-drive replays the stored (arguments, extras) pair through ``run_recorded``.
    from tai42_skeleton.operations.tool_runs import reconcile, supervisor

    captured: dict = {}

    async def _fake_run_recorded(tool_name, arguments, *, extras=None, crash_resume_eligible) -> None:
        captured.update(
            tool_name=tool_name, arguments=arguments, extras=extras, crash_resume_eligible=crash_resume_eligible
        )

    monkeypatch.setattr(supervisor, "run_recorded", _fake_run_recorded)
    record = {
        "tool_name": "alpha",
        "arguments": json.dumps({"x": 1}),
        "extras": json.dumps({"warm": "y"}),
        "state_context": _STATE_CONTEXT.model_dump_json(),
    }
    await reconcile._crash_resume("r-x", record)
    # The re-driven record stays crash-resume eligible, so it keeps its tool's flag.
    assert captured == {
        "tool_name": "alpha",
        "arguments": {"x": 1},
        "extras": {"warm": "y"},
        "crash_resume_eligible": True,
    }


@pytest.mark.parametrize(
    ("acted", "owner"),
    [({"principal": "alice"}, "alice"), ({"principal": "alice", "key": "svc-key"}, "svc-key"), ({}, None)],
    ids=["an-account", "a-key", "nobody"],
)
async def test_crash_resume_re_drive_is_attributed_to_the_runs_owner_not_the_reader(
    wired, monkeypatch, acted, owner
) -> None:
    from tai42_contract.monitoring import RunAttribution

    from tai42_skeleton.operations.tool_runs import reconcile, supervisor
    from tai42_skeleton.tools.attribution import get_run_attribution, run_attribution

    seen: list[RunAttribution | None] = []

    async def _fake_run_recorded(tool_name, arguments, *, extras=None, crash_resume_eligible) -> None:
        seen.append(get_run_attribution())

    async def _revoked(user_id):
        return None

    monkeypatch.setattr(supervisor, "run_recorded", _fake_run_recorded)
    monkeypatch.setattr(reconcile, "_rebuild_crash_resume_identity", _revoked)
    record = {"tool_name": "alpha", "state_context": _STATE_CONTEXT.model_dump_json(), **acted}
    reader = RunAttribution(user_id="reader")
    with run_attribution(reader):
        await reconcile._crash_resume("r-owner", record)
        assert get_run_attribution() is reader
    assert seen == [None if owner is None else RunAttribution(user_id=owner)]


async def test_crash_resume_re_drive_uses_the_original_runs_secret_capability_not_the_readers(
    wired, monkeypatch
) -> None:
    # The re-drive runs on a READ path under the reader's ambient context. The secret-read
    # capability the re-drive acts under must be the ORIGINAL run key's, never the reader's:
    # a NON-admin original key must keep the secret fence closed even when an ADMIN reader
    # triggered the reconcile, and an ADMIN original key must open it even under a NON-admin
    # reader — the escalation guard in both directions.
    from tai42_contract.access_control import (
        caller_may_read_secrets,
        reset_request_secret_capability,
        set_request_secret_capability,
    )

    from tai42_skeleton.authz.identity import CallerIdentity
    from tai42_skeleton.operations.tool_runs import reconcile, supervisor

    seen: dict = {}

    async def _fake_run_recorded(tool_name, arguments, *, extras=None, crash_resume_eligible) -> None:
        # The same read ``_SupervisedRunContext.capture`` makes at the top of ``run_recorded``.
        seen["secret_capable"] = caller_may_read_secrets()

    monkeypatch.setattr(supervisor, "run_recorded", _fake_run_recorded)

    record = {
        "tool_name": "alpha",
        "arguments": "{}",
        "extras": "{}",
        "key": "svc-key",
        "state_context": _STATE_CONTEXT.model_dump_json(),
    }

    # Non-admin original key, admin reader: fence must stay CLOSED.
    async def _non_admin(user_id):
        return CallerIdentity(user_id=user_id, is_admin=False)

    monkeypatch.setattr(reconcile, "_rebuild_crash_resume_identity", _non_admin)
    token = set_request_secret_capability(True)
    try:
        await reconcile._crash_resume("r-sec-closed", record)
    finally:
        reset_request_secret_capability(token)
    assert seen["secret_capable"] is False

    # Admin original key, non-admin reader: fence must OPEN.
    async def _admin(user_id):
        return CallerIdentity(user_id=user_id, is_admin=True)

    monkeypatch.setattr(reconcile, "_rebuild_crash_resume_identity", _admin)
    token = set_request_secret_capability(False)
    try:
        await reconcile._crash_resume("r-sec-open", record)
    finally:
        reset_request_secret_capability(token)
    assert seen["secret_capable"] is True


@pytest.mark.parametrize("carries_authority", [True, False])
async def test_a_re_drive_has_the_acting_value_of_the_original_run_not_the_reader_s(
    wired, monkeypatch, carries_authority: bool
) -> None:
    from tai42_contract.access_control import acting_identity

    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import CallerIdentity
    from tai42_skeleton.operations.tool_runs import reconcile, supervisor

    original = CallerIdentity(user_id="svc-key", principal="alice") if carries_authority else None
    seen: list[str | None] = []

    async def _fake_run_recorded(tool_name, arguments, *, extras=None, crash_resume_eligible) -> None:
        seen.append(acting_identity())

    async def _rebuilt(user_id):
        return original

    monkeypatch.setattr(supervisor, "run_recorded", _fake_run_recorded)
    monkeypatch.setattr(reconcile, "_rebuild_crash_resume_identity", _rebuilt)
    record = {
        "tool_name": "alpha",
        "arguments": "{}",
        "extras": "{}",
        "key": "svc-key",
        "state_context": _STATE_CONTEXT.model_dump_json(),
    }
    with execution_identity_scope(original):
        expected = acting_identity()
    with execution_identity_scope(CallerIdentity(user_id="reader", principal="reader")):
        readers = acting_identity()
        await reconcile._crash_resume("r-acting", record)
        assert acting_identity() == readers

    assert readers is not None
    assert (expected is None) is not carries_authority
    assert seen == [expected]


async def test_crash_resume_fails_closed_on_the_secret_fence_when_the_key_lost_authority(wired, monkeypatch) -> None:
    # The original key no longer carries authority (rebuild yields ``None``): the re-drive binds
    # an identity-less execution and the secret fence must be CLOSED, never inheriting the
    # reader's open capability.
    from tai42_contract.access_control import (
        caller_may_read_secrets,
        reset_request_secret_capability,
        set_request_secret_capability,
    )

    from tai42_skeleton.operations.tool_runs import reconcile, supervisor

    seen: dict = {}

    async def _fake_run_recorded(tool_name, arguments, *, extras=None, crash_resume_eligible) -> None:
        seen["secret_capable"] = caller_may_read_secrets()

    monkeypatch.setattr(supervisor, "run_recorded", _fake_run_recorded)

    async def _revoked(user_id):
        return None

    monkeypatch.setattr(reconcile, "_rebuild_crash_resume_identity", _revoked)
    record = {
        "tool_name": "alpha",
        "arguments": "{}",
        "extras": "{}",
        "key": "svc-key",
        "state_context": _STATE_CONTEXT.model_dump_json(),
    }
    token = set_request_secret_capability(True)
    try:
        await reconcile._crash_resume("r-sec-revoked", record)
    finally:
        reset_request_secret_capability(token)
    assert seen["secret_capable"] is False


async def test_create_run_stores_neither_for_an_unflagged_run(wired) -> None:
    store, fake, settings = wired
    # An un-flagged run stores none of the re-drive inputs even when a subject was passed: the
    # state context lands only on crash-resume records.
    await store.create_run(
        fake,
        "r2",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=settings.result_ttl_seconds,
        liveness_ttl_seconds=settings.liveness_ttl_seconds,
        recent_runs_limit=settings.recent_runs_limit,
        principal="u1",
        state_context=_STATE_CONTEXT,
    )
    record = await store.get_run(fake, "r2")
    assert record is not None
    assert "crash_resume" not in record
    assert "arguments" not in record
    assert "state_context" not in record


async def test_reconcile_redispatches_a_flagged_lost_run(wired, monkeypatch) -> None:
    store, fake, settings = wired
    spawned: list[tuple[str, dict]] = []
    monkeypatch.setattr(ops, "_spawn_crash_resume", lambda run_id, record: spawned.append((run_id, record)))
    await store.create_run(
        fake,
        "r3",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=settings.result_ttl_seconds,
        liveness_ttl_seconds=settings.liveness_ttl_seconds,
        recent_runs_limit=settings.recent_runs_limit,
        principal="u1",
        arguments={"x": 1},
        state_context=_STATE_CONTEXT,
        crash_resume=True,
    )
    record = await store.get_run(fake, "r3")
    assert record is not None
    # Liveness expired (dead supervisor): the reconciler marks it lost AND re-dispatches.
    result = await _reconcile_lost_with_liveness(fake, store, "r3", record, liveness_present=False, ttl=60)
    assert result["status"] == "lost"
    assert len(spawned) == 1
    assert spawned[0][0] == "r3"


async def test_reconcile_does_not_redispatch_an_unflagged_lost_run(wired, monkeypatch) -> None:
    store, fake, settings = wired
    spawned: list = []
    monkeypatch.setattr(ops, "_spawn_crash_resume", lambda run_id, record: spawned.append(run_id))
    await store.create_run(
        fake,
        "r4",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=settings.result_ttl_seconds,
        liveness_ttl_seconds=settings.liveness_ttl_seconds,
        recent_runs_limit=settings.recent_runs_limit,
        principal="u1",
    )
    record = await store.get_run(fake, "r4")
    assert record is not None
    result = await _reconcile_lost_with_liveness(fake, store, "r4", record, liveness_present=False, ttl=60)
    # The quiet lost EXACTLY — no re-dispatch.
    assert result["status"] == "lost"
    assert spawned == []


async def test_reconcile_transient_meta_read_raises(monkeypatch) -> None:
    # A transient/store failure reading the tool's registration meta is NOT the
    # absent-tool case: it propagates, so a flagged run is never silently un-flagged.
    async def _boom(name):
        raise RuntimeError("meta store unavailable")

    monkeypatch.setattr(reconcile_mod, "tai42_app", SimpleNamespace(tools=SimpleNamespace(get_tool=_boom)))
    with pytest.raises(RuntimeError, match="meta store unavailable"):
        await reconcile_mod._tool_declares_crash_resume("alpha")


async def test_reconcile_unregistered_tool_unflagged(monkeypatch) -> None:
    # An unregistered name is the sole swallowed case → un-flagged (False).
    async def _unknown(name):
        raise UnknownToolError(name)

    monkeypatch.setattr(reconcile_mod, "tai42_app", SimpleNamespace(tools=SimpleNamespace(get_tool=_unknown)))
    assert await reconcile_mod._tool_declares_crash_resume("ghost") is False


async def test_reconcile_leaves_a_live_run_untouched(wired, monkeypatch) -> None:
    store, fake, settings = wired
    spawned: list = []
    monkeypatch.setattr(ops, "_spawn_crash_resume", lambda run_id, record: spawned.append(run_id))
    await store.create_run(
        fake,
        "r5",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=settings.result_ttl_seconds,
        liveness_ttl_seconds=settings.liveness_ttl_seconds,
        recent_runs_limit=settings.recent_runs_limit,
        principal="u1",
        arguments={},
        state_context=_STATE_CONTEXT,
        crash_resume=True,
    )
    record = await store.get_run(fake, "r5")
    assert record is not None
    # Liveness present → never reconciled, never re-dispatched.
    result = await _reconcile_lost_with_liveness(fake, store, "r5", record, liveness_present=True, ttl=60)
    assert result["status"] == "running"
    assert spawned == []


async def test_a_crash_resume_spawned_inside_a_bounded_run_starts_as_a_root_that_inherits_no_bound(
    monkeypatch,
) -> None:
    # The reconcile runs on a reader's path, maybe inside a bounded run (a backend job, an armed
    # turn): the re-drive is a new root of execution, so it reads none of the reader's scope, its
    # bound included, and stays enrolled in the drain registry until it ends.
    from tai42_kit.utils.run_bound import bounded_run, run_bound

    from tai42_skeleton.operations.tool_runs import reconcile, supervisor

    seen: list[object] = []

    async def _fake_run_recorded(tool_name, arguments, *, extras=None, crash_resume_eligible) -> None:
        seen.append(run_bound())

    monkeypatch.setattr(supervisor, "run_recorded", _fake_run_recorded)
    async with bounded_run(60):
        reconcile._spawn_crash_resume(
            "r-root", {"tool_name": "alpha", "state_context": _STATE_CONTEXT.model_dump_json()}
        )
        (task,) = [t for t in supervisor._SUPERVISORS if t.get_name() == "tai-crash-resume-r-root"]
    await task

    assert seen == [None]
    assert task not in supervisor._SUPERVISORS


@pytest.mark.parametrize(
    ("arguments", "extras", "subject"),
    [
        ({"x": float("nan")}, {}, "the arguments of tool 'alpha'"),
        ({"x": 1}, {"warm": float("inf")}, "the extras of tool 'alpha'"),
    ],
)
async def test_create_run_refuses_a_non_finite_float_in_what_a_crash_resume_stores(
    wired, arguments, extras, subject
) -> None:
    store, fake, settings = wired
    with pytest.raises(NonFiniteNumberError, match=f"^{re.escape(subject)} holds a number JSON cannot carry"):
        await store.create_run(
            fake,
            "r-nan",
            "alpha",
            "2026-01-01T00:00:00",
            1.0,
            result_ttl_seconds=settings.result_ttl_seconds,
            liveness_ttl_seconds=settings.liveness_ttl_seconds,
            recent_runs_limit=settings.recent_runs_limit,
            principal="u1",
            arguments=arguments,
            extras=extras,
            state_context=_STATE_CONTEXT,
            crash_resume=True,
        )
