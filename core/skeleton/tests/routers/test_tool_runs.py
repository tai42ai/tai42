"""Background tool-runs router: submit (202), single-run GET, per-tool list, the
supervisor's terminal writes, and the one-way ``lost`` reconciliation.

Handlers are driven directly (the router-test pattern). Redis is a focused
in-memory fake yielded at the router's ``client_ctx`` seam (submit, GET, list,
and the spawned supervisor all share the one store); the ``tai42_app.tools`` facet
is a stand-in whose ``run_tool`` records its call (incl. ``offload_sync``) and
returns/raises/gates on demand.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastmcp.tools import Tool
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.retry import RetryLevel
from tai42_contract.states import StateContext
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from tai42_skeleton.app import server as server_module
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.operations.tool_runs import capacity
from tai42_skeleton.operations.tool_runs.doors import list_tool_runs
from tai42_skeleton.operations.tool_runs.in_flight import _SUPERVISORS
from tai42_skeleton.operations.tool_runs.reconcile import _reconcile_lost_with_liveness
from tai42_skeleton.operations.tool_runs.store import ToolRunStore
from tai42_skeleton.operations.tool_runs.supervisor import _drain_supervisors, _refresh_liveness_loop
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.routers import tool_runs as router
from tai42_skeleton.routers import tools as tools_router
from tai42_skeleton.routers.tool_runs_settings import ToolRunsSettings
from tai42_skeleton.tools.binding.facet import ToolBinding

from .._fakes.caller_identity import bound_caller_identity, bound_request_caller_id, caller_identity, executing_as
from .._fakes.client_ctx import client_ctx_raising
from .._fakes.function_tool import function_tool_running
from .._fakes.runnable_tools import RunnableTools
from .._fakes.tool_runs_redis import FakeRedis
from .._fakes.tool_runs_wiring import wire_tool_runs
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_error, response_json
from ._json_body_stand_in import json_body_stand_in


def _interactions_double() -> SimpleNamespace:
    """The ``app.interactions`` seam the submit path reaches: the real visit + its shaping helpers.

    The interactions store is unconfigured in these router tests, so a non-parking run normalises
    to its plain result.
    """
    return SimpleNamespace(
        visit=visit_module.visit,
        run_answer=visit_module.run_answer,
        normalise_started=visit_module.normalise_started,
    )


@pytest.fixture(autouse=True)
def _entered_through_the_tools_door(door_context: StateContext, a_logged_in_caller: None) -> None:
    """The submit door reads the door its request entered through and its logged-in caller, as its entry binds them."""


@pytest.fixture(autouse=True)
def _tool_runs_store_configured(monkeypatch):
    # the tool-run surface is OFF with no Redis. These tests exercise the ON
    # feature, so configure its store — the fake connection still stands in; only the
    # presence gate reads this env var.
    monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")


# -- request builders --------------------------------------------------------


def _post(body: bytes) -> Request:
    return http_request("POST", "/api/tool-runs", body=body, after_body="disconnect")


def _list(tool_name: str | None = None) -> Request:
    return json_body_stand_in(query_params={} if tool_name is None else {"tool_name": tool_name})


@contextmanager
def _identity(*, user_id: str | None = None, owner: str | None = None) -> Iterator[None]:
    """Bind a caller identity for the duration of a door call: ``owner`` set makes it
    a RESTRICTED owned key (isolated to its OWN id ``user_id``, NOT its owner —
    each key is its own island), ``owner=None`` an unrestricted caller. Binds the execution
    identity the access-control guard binds. Tests pass an ``owner``
    DIFFERENT from ``user_id`` so the key-own-vs-owner distinction is exercised."""
    with bound_caller_identity(user_id, owner=owner):
        yield


# -- wiring ------------------------------------------------------------------


@pytest.fixture
def wired(monkeypatch):
    fake = FakeRedis()
    settings = ToolRunsSettings()

    ctx = client_ctx_yielding(fake)

    clock = {"t": datetime(2026, 1, 1, tzinfo=UTC)}

    wire_tool_runs(monkeypatch, client_ctx=ctx, settings=settings, now=lambda: clock["t"])
    # Isolate the per-worker concurrency counter per test (auto-restored).
    monkeypatch.setattr(capacity, "_ACTIVE_RUNS", 0)

    def install_tools(registered: set[str] | None = None) -> RunnableTools:
        # The submit door resolves the name against the registry up front; the default set
        # covers the tool names the happy-path tests submit.
        tools = RunnableTools(registered if registered is not None else {"alpha", "slow"})
        # The submit path drives the shared visit through ``tai42_app.interactions``, so the
        # fake impl carries that seam.
        monkeypatch.setattr(
            tai42_app, "_impl", SimpleNamespace(tools=tools, preset_manager=None, interactions=_interactions_double())
        )
        return tools

    yield SimpleNamespace(
        fake=fake,
        settings=settings,
        clock=clock,
        monkeypatch=monkeypatch,
        store=ToolRunStore(settings.key_prefix),
        install_tools=install_tools,
    )

    # No supervisor may outlive the test — cancel any that gated open.
    for task in list(_SUPERVISORS):
        task.cancel()


async def _drain() -> None:
    """Run every spawned supervisor to completion (they self-remove on done)."""
    tasks = list(_SUPERVISORS)
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), WAIT_TIMEOUT_S)


# -- submit → poll → succeeded ----------------------------------------------


async def test_submit_returns_202_and_run_id(wired):
    wired.install_tools()
    resp = await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {"x": 2}}'))
    assert resp.status_code == 202
    assert isinstance(response_data(resp)["run_id"], str)
    await _drain()


@pytest.mark.parametrize(
    ("body", "level"),
    [
        (b'{"tool_name": "alpha", "retry": "returned_failure"}', RetryLevel.RETURNED_FAILURE),
        (b'{"tool_name": "alpha"}', RetryLevel.NEVER_REACHED),
    ],
)
async def test_a_submitted_run_runs_at_the_body_s_retry_choice(wired, body, level):
    tools = wired.install_tools()
    resp = await router.submit_run(_post(body))
    assert resp.status_code == 202
    await _drain()
    assert tools.retries == [level]


async def test_a_submit_with_a_retry_choice_it_does_not_know_is_400_and_records_nothing(wired):
    wired.install_tools()
    resp = await router.submit_run(_post(b'{"tool_name": "alpha", "retry": "always"}'))
    assert resp.status_code == 400
    assert response_error(resp) == "'retry' must be one of: never, never_reached, not_known, returned_failure"
    assert await list_tool_runs("alpha") == []


async def test_submit_poll_succeeded_round_trip(wired):
    tools = wired.install_tools()
    tools.result = {"ok": 1}
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {"x": 2}}')))["run_id"]

    # Before the run finishes it reads as running (created record + liveness).
    assert response_data(await router.get_run(path_params_request(run_id=run_id)))["status"] == "running"

    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "succeeded"
    assert data["result"] == {"ok": 1}
    assert data["tool_name"] == "alpha"
    assert data["started_at"]
    assert data["finished_at"]
    # The background path runs through the same seam with the sync offload gate on.
    assert tools.calls == [("alpha", {"x": 2}, True)]


async def test_submit_poll_running_then_succeeded_with_gate(wired):
    tools = wired.install_tools()
    tools.result = "done"
    tools.gate = asyncio.Event()
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "slow", "arguments": {}}')))["run_id"]
    await asyncio.sleep(0)  # let the supervisor reach the gate

    assert response_data(await router.get_run(path_params_request(run_id=run_id)))["status"] == "running"
    tools.gate.set()
    await _drain()
    assert response_data(await router.get_run(path_params_request(run_id=run_id)))["status"] == "succeeded"


# -- failure surfaces as a record -------------------------------------------


async def test_failed_tool_records_failed_and_error(wired):
    tools = wired.install_tools()
    tools.exc = RuntimeError("boom")
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "failed"
    assert data["error"] == "boom"
    assert "result" not in data
    assert data["finished_at"]


async def test_a_failed_terminal_records_the_plain_message_and_the_outcome_whole(wired):
    tools = wired.install_tools()
    tools.exc = RunTerminalFailed({"reason": "aborted", "detail": {"n": 1}})
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "failed"
    assert data["error"] == "tool run failed"
    assert data["outcome"] == {"reason": "aborted", "detail": {"n": 1}}
    assert "result" not in data
    assert data["finished_at"]
    (entry,) = response_data(await router.list_tool_runs(_list("alpha")))
    assert "outcome" not in entry
    assert "error" not in entry


async def test_a_plain_raise_records_its_message_and_no_outcome(wired):
    tools = wired.install_tools()
    tools.exc = RuntimeError("boom")
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["error"] == "boom"
    assert "outcome" not in data


async def test_a_failed_terminal_whose_outcome_cannot_be_encoded_records_the_named_refusal(wired):
    tools = wired.install_tools()
    tools.exc = RunTerminalFailed({"detail": {"text": "lone \ud800 surrogate"}})
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "failed"
    assert "'alpha'" in data["error"]
    assert "cannot be JSON-encoded at $" in data["error"]
    assert "detail" in data["error"]
    assert "outcome" not in data


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
async def test_a_result_holding_a_non_finite_float_records_a_failed_run_naming_why(wired, number):
    tools = wired.install_tools()
    tools.result = {"v": [number]}
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "failed"
    assert data["error"] == f"the result of tool 'alpha' holds a number JSON cannot carry ({number})"
    assert "result" not in data
    assert data["finished_at"]


async def test_a_failed_terminal_whose_outcome_holds_a_non_finite_float_records_why_and_no_outcome(wired):
    tools = wired.install_tools()
    tools.exc = RunTerminalFailed({"detail": {"n": float("nan")}})
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "failed"
    assert data["error"] == "the outcome of tool 'alpha' holds a number JSON cannot carry (nan)"
    assert "outcome" not in data


class _Colour(Enum):
    """An enum whose member is no JSON value."""

    RED = "red"


async def test_a_failed_terminal_whose_outcome_holds_an_object_json_has_no_form_for_records_why_and_no_outcome(wired):
    tools = wired.install_tools()
    tools.exc = RunTerminalFailed({"detail": {"colour": _Colour.RED}})
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "failed"
    assert data["error"] == "the outcome of tool 'alpha' has no JSON: Object of type _Colour is not JSON serializable"
    assert "outcome" not in data


class _Unprintable:
    """An object that has no text."""

    def __repr__(self) -> str:
        raise ValueError("no text")


_NUMBER_OF_TOO_MANY_DIGITS = 10**5000


@pytest.mark.parametrize(
    ("held", "reason"),
    [
        pytest.param(
            _Unprintable(),
            "the outcome of tool 'alpha' has no JSON: Object of type _Unprintable is not JSON serializable",
            id="an-object",
        ),
        pytest.param(
            _NUMBER_OF_TOO_MANY_DIGITS, "the outcome of tool 'alpha' has no JSON: Exceeds the limit", id="a-number"
        ),
        pytest.param({_NUMBER_OF_TOO_MANY_DIGITS: "\ud800"}, "Exceeds the limit", id="a-key-above-a-lone-surrogate"),
    ],
)
async def test_a_failed_terminal_whose_outcome_has_no_text_records_why_and_no_outcome(wired, caplog, held, reason):
    tools = wired.install_tools()
    tools.exc = RunTerminalFailed({"detail": held})
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    data = response_data(await router.get_run(path_params_request(run_id=run_id)))
    assert data["status"] == "failed"
    assert data["error"].startswith(reason)
    assert "outcome" not in data
    assert "tool run failed: <dict whose repr raised ValueError>" in caplog.text


async def test_unknown_tool_is_rejected_404_before_a_record_is_created(wired):
    # An unknown name is resolved against the registry up front and rejected with
    # a loud 404 — no ``running`` record is created and no supervisor is spawned,
    # so a typo can never pollute the store or masquerade as a runtime failure.
    wired.install_tools(registered={"alpha"})
    resp = await router.submit_run(_post(b'{"tool_name": "nope", "arguments": {}}'))
    assert resp.status_code == 404
    assert "unknown tool" in response_error(resp)
    assert list(_SUPERVISORS) == []


# -- supervisor task failure surfaces at completion time ---------------------


async def test_supervisor_setup_failure_is_logged_loudly(wired, caplog):
    # A failure BEFORE the inner try (here the ``client_ctx`` enter raising because
    # Redis died after submit) escapes the record-writing guard; the done-callback
    # must log it with run_id/tool_name at completion time instead of leaving it to
    # asyncio's nondeterministic GC-time "never retrieved" message.
    wired.install_tools(registered={"alpha"})

    boom_ctx = client_ctx_raising(RuntimeError, "redis gone")

    resp = await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}'))
    assert resp.status_code == 202  # the record was created before the supervisor ran
    wire_tool_runs(wired.monkeypatch, client_ctx=boom_ctx)
    with caplog.at_level("ERROR"):
        await _drain()
    assert "supervisor task failed" in caplog.text
    assert "redis gone" in caplog.text


# -- concurrency cap ---------------------------------------------------------


async def test_concurrency_cap_returns_503_then_frees_slot(wired):
    # Cap forced to 1: the first (blocked) run holds the only slot, the second is
    # refused with a 503 naming the env var, and once the first finishes and frees
    # its slot a third submit is accepted again.
    tools = wired.install_tools(registered={"slow"})
    tools.result = "ok"
    tools.gate = asyncio.Event()
    wire_tool_runs(wired.monkeypatch, settings=ToolRunsSettings(max_concurrent_runs=1))

    first = await router.submit_run(_post(b'{"tool_name": "slow", "arguments": {}}'))
    assert first.status_code == 202
    await asyncio.sleep(0)  # let the supervisor reach the gate and hold the slot

    second = await router.submit_run(_post(b'{"tool_name": "slow", "arguments": {}}'))
    assert second.status_code == 503
    assert "TAI_TOOL_RUNS_MAX_CONCURRENT_RUNS" in response_error(second)

    # Release the first run and drain it; its done-callback returns the slot.
    tools.gate.set()
    await _drain()
    assert capacity._ACTIVE_RUNS == 0

    third = await router.submit_run(_post(b'{"tool_name": "slow", "arguments": {}}'))
    assert third.status_code == 202
    await _drain()


async def test_create_run_failure_returns_the_concurrency_slot(wired):
    # If ``create_run`` raises after the slot is reserved, the slot must be
    # returned (and the error re-raised loudly) so a later submit is not falsely
    # refused.
    wired.install_tools(registered={"alpha"})

    wire_tool_runs(wired.monkeypatch, client_ctx=client_ctx_raising(RuntimeError, "redis down"))
    with pytest.raises(RuntimeError, match="redis down"):
        await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}'))
    assert capacity._ACTIVE_RUNS == 0

    # A follow-up submit against a working store is accepted, proving the slot came back.
    wire_tool_runs(wired.monkeypatch, client_ctx=client_ctx_yielding(wired.fake))
    resp = await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}'))
    assert resp.status_code == 202
    await _drain()


# -- shutdown drain ----------------------------------------------------------


async def test_drain_supervisors_records_failed_shutdown_and_drains(wired):
    # A run in flight at shutdown is cancelled by the drain handler; its
    # cancellation branch CAS-writes a ``failed`` record carrying the shutdown
    # string, and the supervisor task set drains.
    tools = wired.install_tools(registered={"slow"})
    tools.gate = asyncio.Event()  # never set — the run is in flight at drain
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "slow", "arguments": {}}')))["run_id"]
    await asyncio.sleep(0)  # let the supervisor reach the gate
    assert [t for t in _SUPERVISORS if not t.done()]

    await _drain_supervisors()
    await asyncio.sleep(0)  # let the done-callbacks settle

    record = await wired.store.get_run(wired.fake, run_id)
    assert record["status"] == "failed"
    assert record["error"] == "the server is shutting down before the tool-run completed"
    assert record["finished_at"]
    assert set() == _SUPERVISORS


async def test_drain_supervisors_does_not_overwrite_a_pre_lost_record(wired, caplog):
    # A run already reconciled to ``lost`` (dead-process reader) must not be flipped
    # by the cancelled supervisor's terminal write — the one-way CAS gates it out and
    # the supervisor logs the skip.
    tools = wired.install_tools(registered={"slow"})
    tools.gate = asyncio.Event()
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "slow", "arguments": {}}')))["run_id"]
    await asyncio.sleep(0)

    # Drop liveness while still ``running`` and read it: the reader persists ``lost``.
    await wired.fake.delete(wired.store.liveness_key(run_id))
    assert response_data(await router.get_run(path_params_request(run_id=run_id)))["status"] == "lost"

    with caplog.at_level("WARNING"):
        await _drain_supervisors()
        await asyncio.sleep(0)

    record = await wired.store.get_run(wired.fake, run_id)
    assert record["status"] == "lost"  # not overwritten
    assert "one-way lost" in caplog.text
    assert set() == _SUPERVISORS


# -- request-validation parity with the sync route --------------------------


@pytest.mark.parametrize(
    ("body", "status", "fragment"),
    [
        (b"not json", 400, "invalid JSON"),
        (b"[]", 400, "JSON object"),
        (b'{"arguments": {}}', 400, "tool_name"),
    ],
)
async def test_submit_request_errors_match_sync_shape(wired, body, status, fragment):
    wired.install_tools()
    resp = await router.submit_run(_post(body))
    assert resp.status_code == status
    payload = response_json(resp)
    assert set(payload) == {"error"}
    assert fragment in payload["error"]


async def test_sync_route_body_validation_matches(wired):
    # Both doors share the one parser + field shape, so the sync door rejects a bad
    # body identically to the background door.
    wired.install_tools()
    assert response_error(await tools_router.run_tool(_post(b"not json"))) == "invalid JSON body"
    missing = response_json(await tools_router.run_tool(_post(b'{"arguments": {}}')))
    assert missing["error"] == "body must contain a non-empty 'tool_name'"


# -- 404 ---------------------------------------------------------------------


async def test_get_unknown_run_404(wired):
    resp = await router.get_run(path_params_request(run_id="does-not-exist"))
    assert resp.status_code == 404
    assert "not found" in response_error(resp)


# -- lost reconciliation -----------------------------------------------------


async def _seed_running(wired, run_id: str, tool_name: str = "alpha") -> None:
    started = wired.clock["t"].isoformat()
    await wired.store.create_run(
        wired.fake,
        run_id,
        tool_name,
        started,
        wired.clock["t"].timestamp(),
        result_ttl_seconds=wired.settings.result_ttl_seconds,
        liveness_ttl_seconds=wired.settings.liveness_ttl_seconds,
        recent_runs_limit=wired.settings.recent_runs_limit,
    )


async def test_running_with_liveness_is_not_lost(wired):
    await _seed_running(wired, "r1")
    assert response_data(await router.get_run(path_params_request(run_id="r1")))["status"] == "running"


async def test_process_death_persists_lost_and_stays(wired):
    await _seed_running(wired, "r1")
    # Simulate process death: the liveness key expired and no supervisor
    # ``finally`` ran to write a terminal record.
    await wired.fake.delete(wired.store.liveness_key("r1"))

    data = response_data(await router.get_run(path_params_request(run_id="r1")))
    assert data["status"] == "lost"
    assert data["finished_at"]

    # It is persisted (stored status is now lost) and one-way: even a resurrected
    # liveness key cannot flip it back — reconciliation only acts on running.
    assert (await wired.store.get_run(wired.fake, "r1"))["status"] == "lost"
    await wired.store.refresh_liveness(
        wired.fake,
        "r1",
        tool_name="alpha",
        key=None,
        result_ttl_seconds=wired.settings.result_ttl_seconds,
        liveness_ttl_seconds=wired.settings.liveness_ttl_seconds,
    )
    assert response_data(await router.get_run(path_params_request(run_id="r1")))["status"] == "lost"


async def test_terminal_write_cannot_overwrite_a_lost(wired):
    # A run whose liveness dropped while still ``running`` is reconciled to ``lost``
    # by a reader; the supervisor's later terminal write (the tool actually
    # finished) must be gated out by the compare-and-set — ``lost`` is one-way, so
    # it never flips to ``succeeded``.
    await _seed_running(wired, "r1")
    await wired.fake.delete(wired.store.liveness_key("r1"))
    assert response_data(await router.get_run(path_params_request(run_id="r1")))["status"] == "lost"

    persisted = await wired.store.mark_terminal_if_running(
        wired.fake,
        "r1",
        {"status": "succeeded", "finished_at": wired.clock["t"].isoformat(), "result": json.dumps("done")},
        wired.settings.result_ttl_seconds,
    )
    assert persisted is False
    data = response_data(await router.get_run(path_params_request(run_id="r1")))
    assert data["status"] == "lost"
    assert "result" not in data


async def test_terminal_cas_writes_only_from_running(wired):
    # The CAS transitions a still-``running`` record (returns True) and refuses any
    # record that already reached a terminal state (returns False, no clobber).
    await _seed_running(wired, "r1")
    ttl = wired.settings.result_ttl_seconds
    ok = await wired.store.mark_terminal_if_running(
        wired.fake, "r1", {"status": "succeeded", "finished_at": "t", "result": json.dumps(1)}, ttl
    )
    assert ok is True
    again = await wired.store.mark_terminal_if_running(
        wired.fake, "r1", {"status": "failed", "finished_at": "t", "error": "no"}, ttl
    )
    assert again is False
    assert (await wired.store.get_run(wired.fake, "r1"))["status"] == "succeeded"


async def test_reconcile_reflects_real_terminal_when_cas_loses_the_race(wired):
    # A reader read a stale ``running`` snapshot with liveness absent, but the
    # supervisor's ``succeeded`` write landed before the reader's CAS: the CAS is
    # rejected and the reader reflects the REAL terminal record, never a spurious
    # ``lost``.
    await _seed_running(wired, "r1")
    await wired.store.mark_terminal_if_running(
        wired.fake,
        "r1",
        {"status": "succeeded", "finished_at": wired.clock["t"].isoformat(), "result": json.dumps(1)},
        wired.settings.result_ttl_seconds,
    )
    stale = {"tool_name": "alpha", "status": "running", "started_at": wired.clock["t"].isoformat()}
    reconciled = await _reconcile_lost_with_liveness(
        wired.fake, wired.store, "r1", stale, False, wired.settings.result_ttl_seconds
    )
    assert reconciled["status"] == "succeeded"


async def test_liveness_refresher_survives_a_transient_refresh_error():
    # A single failing pass must not permanently kill the refresher: it logs and
    # keeps refreshing on the next cadence. A refresher that died on the error would
    # never set the liveness key, so a live run could be wrongly marked ``lost``.
    class _FlakyOnceRedis(FakeRedis):
        def __init__(self) -> None:
            super().__init__()
            self._blips = 1

        def _set(self, key: str, value: str, ex: int | None = None) -> bool:
            if self._blips > 0:
                self._blips -= 1
                raise RuntimeError("redis blip")
            return super()._set(key, value, ex=ex)

    store = ToolRunStore("trtest:")
    redis = _FlakyOnceRedis()
    settings = ToolRunsSettings(liveness_ttl_seconds=1)  # cadence ~0.33s
    task = asyncio.create_task(
        _refresh_liveness_loop(
            redis,
            store,
            "r1",
            tool_name="alpha",
            key=None,
            result_ttl_seconds=settings.result_ttl_seconds,
            liveness_ttl_seconds=settings.liveness_ttl_seconds,
        )
    )
    try:
        # The first refresh raises; a surviving loop reaches a later successful one
        # that finally sets the liveness key.

        async def alive() -> bool:
            return await redis.get(store.liveness_key("r1")) is not None

        await poll_until(alive)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


# -- list route --------------------------------------------------------------


async def test_list_missing_tool_name_400(wired):
    resp = await router.list_tool_runs(_list(None))
    assert resp.status_code == 400
    assert "tool_name" in response_error(resp)


async def test_list_order_and_trim_to_limit(wired):
    settings = ToolRunsSettings(recent_runs_limit=3)
    wire_tool_runs(wired.monkeypatch, settings=settings)
    store = ToolRunStore(settings.key_prefix)
    base = wired.clock["t"]
    for i in range(5):
        ts = (base + timedelta(seconds=i)).isoformat()
        await store.create_run(
            wired.fake,
            f"r{i}",
            "alpha",
            ts,
            float(i),
            result_ttl_seconds=settings.result_ttl_seconds,
            liveness_ttl_seconds=settings.liveness_ttl_seconds,
            recent_runs_limit=settings.recent_runs_limit,
        )

    entries = response_data(await router.list_tool_runs(_list("alpha")))
    # Newest first, trimmed to the limit.
    assert [e["run_id"] for e in entries] == ["r4", "r3", "r2"]
    for entry in entries:
        assert entry["tool_name"] == "alpha"
        assert entry["status"] == "running"
        assert entry["started_at"]


async def test_list_entries_carry_no_result_or_error(wired):
    await _seed_running(wired, "r1")
    await wired.store.mark_terminal_if_running(
        wired.fake,
        "r1",
        {"status": "succeeded", "finished_at": wired.clock["t"].isoformat(), "result": json.dumps({"secret": 1})},
        wired.settings.result_ttl_seconds,
    )
    await router.get_run(path_params_request(run_id="r1"))  # no effect — already terminal
    entries = response_data(await router.list_tool_runs(_list("alpha")))
    assert len(entries) == 1
    assert "result" not in entries[0]
    assert "error" not in entries[0]
    assert entries[0]["status"] == "succeeded"


async def test_list_reconciles_lost_for_a_dead_running_entry(wired):
    await _seed_running(wired, "r1")
    await wired.fake.delete(wired.store.liveness_key("r1"))
    entries = response_data(await router.list_tool_runs(_list("alpha")))
    assert entries[0]["status"] == "lost"


async def test_list_prunes_a_phantom_index_member(wired):
    # A ZSET member whose record hash expired is pruned and skipped, never listed.
    await wired.fake.zadd(wired.store.recent_key("alpha"), {"ghost": 1.0})
    entries = response_data(await router.list_tool_runs(_list("alpha")))
    assert entries == []
    assert await wired.fake.zrevrange(wired.store.recent_key("alpha"), 0, -1) == []


# -- TTL ---------------------------------------------------------------------


async def test_result_ttl_applied_on_create_and_terminal(wired):
    tools = wired.install_tools()
    tools.result = {"ok": True}
    run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    run_key = wired.store.run_key(run_id)
    # A running record outlives its liveness mark by the result's life.
    running_life = wired.settings.liveness_ttl_seconds + wired.settings.result_ttl_seconds
    assert wired.fake.ttl_of(run_key) == running_life
    assert wired.fake.ttl_of(wired.store.recent_key("alpha")) == running_life
    await _drain()
    # The terminal write leaves the result its own life, from the run's end.
    assert wired.fake.ttl_of(run_key) == wired.settings.result_ttl_seconds


# -- end-to-end: a slow SYNC tool outlasting the liveness TTL is NOT lost -----


def _real_binding_for(fn) -> ToolBinding:
    """A real ``ToolBinding`` whose ``get_tool`` yields ``fn`` — the same
    validate/call/offload path the sync door and the supervisor drive, with no
    mocked adapter."""
    app_mock = MagicMock(spec=server_module.TaiMCP)
    # A tool of an item that names no connector: no connection is resolved for it.
    app_mock._manifest.connector_of_module.return_value = None
    app_mock.preset_manager.is_registered.return_value = False  # a plain tool key, never a registered preset
    binding = ToolBinding(app_mock)
    app_mock._tool_binding = binding

    async def _get_tool(key: str) -> Tool:
        return function_tool_running(fn)

    async def _get_tools() -> dict[str, Tool]:
        # The submit door resolves the name against the registry before creating a
        # record; register the submitted name so the real run path is reached.
        return {"slow": function_tool_running(fn)}

    binding.get_tool = _get_tool
    binding.get_tools = _get_tools
    return binding


async def _seed(
    wired,
    run_id: str,
    *,
    tool_name: str = "alpha",
    key: str | None = None,
    principal: str | None = None,
    score: float = 1.0,
) -> None:
    await wired.store.create_run(
        wired.fake,
        run_id,
        tool_name,
        wired.clock["t"].isoformat(),
        score,
        result_ttl_seconds=wired.settings.result_ttl_seconds,
        liveness_ttl_seconds=wired.settings.liveness_ttl_seconds,
        recent_runs_limit=wired.settings.recent_runs_limit,
        principal=principal,
        key=key,
    )


async def test_a_submitted_run_acts_without_its_request_s_sign_in(wired, monkeypatch):
    # The run outlives the request, so it acts as the key and its owner alone: no mark of a
    # request and none of its sign-in details.
    tools = wired.install_tools()
    acted_as: list[CallerIdentity | None] = []
    run_tool = tools.run_tool

    async def _recording(key, arguments, **kwargs):
        acted_as.append(get_execution_identity())
        return await run_tool(key, arguments, **kwargs)

    monkeypatch.setattr(tools, "run_tool", _recording)
    built = caller_identity("keyA", owner="alice")
    signed_in = {"sub": "keyA", "email": "a@site.example", "exp": 1, **(built.claims or {})}
    with bound_request_caller_id("keyA"), executing_as(replace(built, claims=signed_in, is_request=True)):
        await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}'))
    await _drain()
    assert acted_as == [built]


async def test_submit_stamps_principal_and_key_and_writes_the_per_key_index(wired):
    # A restricted owned key (own id "keyA", owner "alice") submits: the run is stamped
    # with the principal "alice" it acts as and the key "keyA" that acted, and pushed onto
    # BOTH the shared index and keyA's per-key index — the principal is NOT the isolation key.
    wired.install_tools()
    with _identity(user_id="keyA", owner="alice"):
        run_id = response_data(await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}')))["run_id"]
    await _drain()
    record = await wired.store.get_run(wired.fake, run_id)
    assert (record["principal"], record["key"]) == ("alice", "keyA")
    assert run_id in await wired.fake.zrevrange(wired.store.recent_key("alpha", "keyA"), 0, -1)
    assert run_id in await wired.fake.zrevrange(wired.store.recent_key("alpha"), 0, -1)
    # The owner claim is not a slice key — no index was written under it.
    assert await wired.fake.zrevrange(wired.store.recent_key("alpha", "alice"), 0, -1) == []


async def test_restricted_get_own_run_200_others_403(wired):
    # keyA owns "ra"; "rb" belongs to a foreign key; "sib" belongs to keyB — a SIBLING
    # owned key of the SAME owner "alice". keyA reads only its own run; both the foreign
    # run AND the same-owner sibling's run are 403 (each key is its own island).
    await _seed(wired, "ra", key="keyA")
    await _seed(wired, "rb", key="bob")
    await _seed(wired, "sib", key="keyB")
    with _identity(user_id="keyA", owner="alice"):
        own = await router.get_run(path_params_request(run_id="ra"))
        assert response_data(own)["run_id"] == "ra"
        other = await router.get_run(path_params_request(run_id="rb"))
        sibling = await router.get_run(path_params_request(run_id="sib"))
    assert other.status_code == 403
    assert response_error(other) == "run belongs to another identity"
    # A same-owner sibling key's run is NOT shared — key-keyed isolation, not owner-keyed.
    assert sibling.status_code == 403


async def test_restricted_list_reads_its_own_index_excluding_other_identities(wired):
    # keyB is a SIBLING owned key of the SAME owner "alice"; its run must still be
    # excluded from keyA's list (key-keyed, not owner-keyed isolation).
    await _seed(wired, "ra", key="keyA", score=1.0)
    await _seed(wired, "rb", key="bob", score=2.0)
    await _seed(wired, "sib", key="keyB", score=3.0)
    with _identity(user_id="keyA", owner="alice"):
        entries = response_data(await router.list_tool_runs(_list("alpha")))
    assert [e["run_id"] for e in entries] == ["ra"]


async def test_restricted_list_stays_complete_when_shared_window_saturated(wired):
    # The truncation regression: keyA's run is the OLDEST, so a shared bounded window
    # would evict it once other identities flood past the cap. Its per-key index
    # keeps it, so its list stays complete — proving a per-key index, not a
    # post-filter over the shared window.
    settings = ToolRunsSettings(recent_runs_limit=3)
    wire_tool_runs(wired.monkeypatch, settings=settings)
    store = ToolRunStore(settings.key_prefix)

    async def seed(run_id: str, own_id: str, score: float) -> None:
        await store.create_run(
            wired.fake,
            run_id,
            "alpha",
            wired.clock["t"].isoformat(),
            score,
            result_ttl_seconds=settings.result_ttl_seconds,
            liveness_ttl_seconds=settings.liveness_ttl_seconds,
            recent_runs_limit=settings.recent_runs_limit,
            key=own_id,
        )

    await seed("keyA-run", "keyA", 0.0)
    for i in range(1, 6):
        await seed(f"bob-{i}", "bob", float(i))

    # The shared window trimmed to the newest 3 evicted keyA's older run…
    assert "keyA-run" not in await wired.fake.zrevrange(store.recent_key("alpha"), 0, -1)
    # …but its own per-key index still lists it complete.
    with _identity(user_id="keyA", owner="alice"):
        entries = response_data(await router.list_tool_runs(_list("alpha")))
    assert [e["run_id"] for e in entries] == ["keyA-run"]


async def test_unrestricted_caller_keeps_full_shared_view(wired):
    await _seed(wired, "ra", key="alice", score=1.0)
    await _seed(wired, "rb", key="bob", score=2.0)
    # An authenticated but unrestricted caller (no owner claim) reads the shared
    # window and may GET any run.
    with _identity(user_id="op1", owner=None):
        entries = response_data(await router.list_tool_runs(_list("alpha")))
        assert {e["run_id"] for e in entries} == {"ra", "rb"}
        assert response_data(await router.get_run(path_params_request(run_id="rb")))["run_id"] == "rb"


async def test_record_no_key_acted_as_readable_by_unrestricted_403_to_restricted(wired):
    # A record no key acted as carries no ``key``. An unrestricted caller reads it; a
    # restricted key sees absent ≠ theirs and is denied.
    await _seed(wired, "old", principal="alice")
    assert "key" not in await wired.store.get_run(wired.fake, "old")
    assert response_data(await router.get_run(path_params_request(run_id="old")))["run_id"] == "old"
    with _identity(user_id="keyA", owner="alice"):
        resp = await router.get_run(path_params_request(run_id="old"))
    assert resp.status_code == 403


async def test_restricted_list_prunes_the_per_identity_index_not_the_shared_one(wired):
    # A phantom (record expired, index member lingers) in a restricted caller's
    # per-key index is pruned from THAT index — never the shared one.
    await wired.fake.zadd(wired.store.recent_key("alpha", "keyA"), {"ghost": 1.0})
    await wired.fake.zadd(wired.store.recent_key("alpha"), {"ghost": 1.0})
    with _identity(user_id="keyA", owner="alice"):
        entries = response_data(await router.list_tool_runs(_list("alpha")))
    assert entries == []
    assert await wired.fake.zrevrange(wired.store.recent_key("alpha", "keyA"), 0, -1) == []
    # The shared index was NOT touched by the restricted list's prune.
    assert await wired.fake.zrevrange(wired.store.recent_key("alpha"), 0, -1) == ["ghost"]


@pytest.mark.usefixtures("as_the_platform")
async def test_slow_sync_tool_over_liveness_ttl_is_not_marked_lost(monkeypatch):
    """A genuinely blocking SYNC tool running LONGER than ``liveness_ttl_seconds``
    must never be reconciled to ``lost`` — the exact regression the thread-offload
    prevents. Driven through the real supervisor (``offload_sync=True``): the sync
    body blocks a worker thread, leaving the loop free for the liveness refresher.

    Timing-dependent by construction. The tool blocks a real thread for ~2.0s while
    the liveness TTL is 1s of REAL wall-clock (``FakeRedis`` driven by
    ``time.monotonic``, matching the refresher's real ``asyncio.sleep`` cadence).
    The 2:1 margin is deliberately generous. Were the offload to regress (the sync
    ran inline), the loop would block, the refresher would stall, liveness would
    lapse at ~1s, the mid-run poll would persist ``lost``, and the one-way CAS would
    keep it ``lost`` — failing this test."""
    fake = FakeRedis(clock=time.monotonic)
    settings = ToolRunsSettings(liveness_ttl_seconds=1)

    wire_tool_runs(monkeypatch, client_ctx=client_ctx_yielding(fake), settings=settings)

    def slow_sync(x: int) -> dict:
        # Block the worker thread well past the 1s liveness TTL, then echo so the
        # body is proven to have run.
        time.sleep(2.0)
        return {"echo": x}

    monkeypatch.setattr(
        tai42_app,
        "_impl",
        SimpleNamespace(tools=_real_binding_for(slow_sync), preset_manager=None, interactions=_interactions_double()),
    )

    try:
        run_id = response_data(await router.submit_run(_post(b'{"tool_name": "slow", "arguments": {"x": 9}}')))[
            "run_id"
        ]

        # Poll PAST the liveness TTL while the tool still blocks on the thread: the
        # refresher (loop free) kept liveness alive, so the run reads running — not
        # lost.
        await asyncio.sleep(1.4)
        assert response_data(await router.get_run(path_params_request(run_id=run_id)))["status"] == "running"

        await _drain()
        data = response_data(await router.get_run(path_params_request(run_id=run_id)))
        assert data["status"] == "succeeded"
        assert data["result"] == {"echo": 9}
    finally:
        # No supervisor may outlive the test.
        for task in list(_SUPERVISORS):
            task.cancel()


# -- the submit door parses the subject through to the spawned supervisor -----


async def test_submit_parses_subject_to_the_supervisor(wired):
    """A body carrying a ``subject`` reaches ``_spawn_supervisor`` as the submit context the
    detached run deposits: the door the request entered through, the subject its one candidate."""
    from tai42_contract.states import SubjectCandidates

    from tai42_skeleton.operations.tool_runs import supervisor as supervisor_module

    wired.install_tools()
    captured: list = []

    def _spy(run_id, tool_name, arguments, submit_context, retry):
        captured.append(submit_context)

    wired.monkeypatch.setattr(supervisor_module, "_spawn_supervisor", _spy)
    body = (
        b'{"tool_name": "alpha", "arguments": {},'
        b' "subject": {"target_kind": "tool", "target_name": "acct-42", "kind": "thread", "key": "t-1"}}'
    )
    resp = await router.submit_run(_post(body))
    assert resp.status_code == 202
    (submit_context,) = captured
    assert submit_context.door == API_TOOLS_DOOR.name
    assert submit_context.candidates == SubjectCandidates(
        target_kind="tool", target_name="acct-42", by_kind={"thread": "t-1"}
    )


async def test_submit_without_subject_spawns_with_none(wired):
    from tai42_skeleton.operations.tool_runs import supervisor as supervisor_module

    wired.install_tools()
    captured: list = []

    def _spy(run_id, tool_name, arguments, submit_context, retry):
        captured.append(submit_context)

    wired.monkeypatch.setattr(supervisor_module, "_spawn_supervisor", _spy)
    resp = await router.submit_run(_post(b'{"tool_name": "alpha", "arguments": {}}'))
    assert resp.status_code == 202
    (submit_context,) = captured
    assert submit_context.door == API_TOOLS_DOOR.name
    assert submit_context.candidates is None


async def test_submit_malformed_subject_is_400(wired):
    # A subject the contract model rejects is a loud 400 at the edge — no slot reserved,
    # no record written, no supervisor spawned.
    wired.install_tools()
    bad = '{"target_kind": "nope", "target_name": "x", "kind": "thread", "key": "k"}'
    body = ('{"tool_name": "alpha", "subject": ' + bad + "}").encode()
    resp = await router.submit_run(_post(body))
    assert resp.status_code == 400
    assert "subject" in response_error(resp)
