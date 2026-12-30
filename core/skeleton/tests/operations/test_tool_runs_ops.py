"""Op-level oracles for the background tool-run operations.

These pin ``submit_run`` / ``get_run`` / ``list_tool_runs`` behavior DIRECTLY
through the operation functions (flat params, typed raises) — independent of the
route adapter that the router tests drive — and pin the declared metadata
(destructive, the tier-1 meta-executor block, reload gate, error classes). Redis
is the focused in-memory fake wired at the operation module's ``client_ctx`` seam.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fakeredis import aioredis
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind, FailedCallResultError, UnavailableError, error_kind
from tai42_contract.interactions import AnswerFormat, InteractionRequest, RunTerminalFailed, SuspendedInteraction
from tai42_contract.secrets import SecretValue
from tai42_contract.states import StateContext, StateSubject, SubjectCandidates
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.app.facets import MonitoringFacet
from tai42_skeleton.connectors.token_injection import CONNECTOR_ERROR_PREFIX
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import BadRequestError, ForbiddenError, NotFoundError, NotSupportedError
from tai42_skeleton.operations import tool_runs as ops
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.operations.tool_runs import ToolRunStore, doors
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.routers.tool_runs_settings import ToolRunsSettings
from tai42_skeleton.runs.chokepoint import note_resumed_interaction, record_outermost_run

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.interactions_redis import FakeRedis as InteractionsFakeRedis
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.runnable_tools import RunnableTools
from .._fakes.tool_runs_redis import FakeRedis
from .._refused_characters import refused_characters
from .._textless_errors import textless_errors

pytestmark = pytest.mark.usefixtures("preset_use_admitted")

# The addressed subject a parkable submit/fire names, and the matching candidates a caller ask
# is seeded and indexed under, so the visit's subject listing reaches the ask.
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="person", key="pA")
_CANDIDATES = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA"})


def _interactions_double() -> SimpleNamespace:
    """The ``app.interactions`` seam the run paths reach: the real visit + its two shaping helpers.

    The background-submit and inline-hook run paths drive the shared visit and shape their terminal
    record through ``tai42_app.interactions.{visit,normalise_started,run_answer}``; this exposes the
    real callables, whose interactions-store seams the tests wire when a park must be read back.
    """
    return SimpleNamespace(
        visit=visit_module.visit,
        run_answer=visit_module.run_answer,
        normalise_started=visit_module.normalise_started,
    )


def _bind_impl(monkeypatch, tools) -> None:
    """Bind a fake ``tai42_app`` exposing the tools double AND the interactions seam."""
    monkeypatch.setattr(
        tai42_app, "_impl", SimpleNamespace(tools=tools, preset_manager=None, interactions=_interactions_double())
    )


def _wire_interactions_store(monkeypatch):
    """Point the visit's interactions-store seams at a fresh fake and mark the store configured.

    Returns the ``(fake, store)`` pair so a caller ask can be seeded and the visit reads it back.
    """
    fake = InteractionsFakeRedis()
    settings = InteractionsSettings()

    monkeypatch.setattr(visit_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)
    return fake, InteractionStore(settings.key_prefix)


async def _seed_caller_ask(
    store: InteractionStore, fake, iid: str, candidates: SubjectCandidates | None = _CANDIDATES
) -> None:
    """Seed one live ``to="caller"`` ask on the ``candidates`` subject, so the visit lists it."""
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=60)
    request = InteractionRequest(
        interaction_id=iid,
        group_id="g1",
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        continuation_state_context=StateContext(door="api:tools", candidates=candidates, thread=None),
        expiry_at=expiry,
        asked_by=[],
    )
    await store.add(fake, request, idle_ttl=86400, to="caller")


@pytest.fixture(autouse=True)
def _entered_through_the_tools_door(door_context: StateContext) -> None:
    """The submit door reads the door its request entered through, as the route's entry deposited it."""


@pytest.fixture(autouse=True)
def _tool_runs_store_configured(monkeypatch):
    # the tool-run surface is OFF with no Redis. These tests exercise the ON
    # feature, so configure its store — the fake connection still stands in; only the
    # presence gate reads this env var.
    monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")


@pytest.fixture
def wired_with_no_caller(monkeypatch):
    """The wired tool-run surface under access control on, its request's caller not logged in."""
    set_access_control(monkeypatch, enable=True)
    fake = FakeRedis()
    settings = ToolRunsSettings()

    monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(ops, "tool_runs_settings", lambda: settings)
    monkeypatch.setattr(ops, "_now", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(ops, "_ACTIVE_RUNS", 0)

    def install(registered: set[str] | None = None) -> RunnableTools:
        tools = RunnableTools(registered if registered is not None else {"alpha"})
        _bind_impl(monkeypatch, tools)
        return tools

    yield SimpleNamespace(
        fake=fake, settings=settings, install=install, monkeypatch=monkeypatch, store=ToolRunStore(settings.key_prefix)
    )

    for task in list(ops._SUPERVISORS):
        task.cancel()


@pytest.fixture
def wired(wired_with_no_caller, a_logged_in_caller):
    """The wired tool-run surface, its request's caller logged in."""
    return wired_with_no_caller


async def _drain() -> None:
    tasks = list(ops._SUPERVISORS)
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), WAIT_TIMEOUT_S)


async def test_submit_returns_run_id_and_runs_through_the_offload_seam(wired):
    tools = wired.install()
    tools.result = {"ok": 1}
    out = await ops.submit_run("alpha", {"x": 2})
    assert isinstance(out["run_id"], str)
    await _drain()
    # Background path runs through the same seam with the sync offload gate on.
    assert tools.calls == [("alpha", {"x": 2}, True)]
    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "succeeded"


async def test_a_crash_resume_submit_with_a_non_finite_argument_is_a_bad_request(wired):
    tools = wired.install()

    async def _get_crash_resume_tool(key):
        return SimpleNamespace(name=key, meta={"tai42/crash_resume": True})

    tools.get_tool = _get_crash_resume_tool
    with pytest.raises(BadRequestError, match=r"^the arguments of tool 'alpha' holds a number JSON cannot carry"):
        await ops.submit_run("alpha", {"x": float("nan")})
    assert await ops.list_tool_runs("alpha") == []


async def test_background_submit_runs_in_a_fresh_root_with_an_explicit_acting_context(wired):
    # The background-submit supervisor is a fresh root: a ContextVar the submitting caller set
    # does NOT leak into the detached run, while the facts the run acts under — the bound
    # execution identity, its secret-read capability, the run attribution and the acting
    # principal — are captured in the submit's context and rebound inside the run.
    from tai42_contract.access_control import (
        caller_may_read_secrets,
        reset_request_secret_capability,
        set_request_secret_capability,
    )
    from tai42_contract.monitoring import RunAttribution

    from tai42_skeleton.authz.execution_identity import (
        get_execution_identity,
        reset_execution_identity,
        set_execution_identity,
    )
    from tai42_skeleton.authz.identity import CallerIdentity
    from tai42_skeleton.tools.attribution import (
        get_run_attribution,
        reset_run_attribution,
        set_run_attribution,
    )

    tools = wired.install()
    probe: contextvars.ContextVar[str] = contextvars.ContextVar("supervisor_probe", default="default")
    seen: dict = {}

    async def _run_tool(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        seen["probe"] = probe.get()
        identity = get_execution_identity()
        seen["identity"] = identity.user_id if identity else None
        seen["secret"] = caller_may_read_secrets()
        attribution = get_run_attribution()
        seen["attribution"] = attribution.user_id if attribution else None
        seen["acting"] = ops.request_identity()
        return {"ok": 1}

    tools.run_tool = _run_tool

    identity = CallerIdentity(user_id="svc-key", is_admin=True, key_fingerprint="")
    id_token = set_execution_identity(identity)
    secret_token = set_request_secret_capability(True)
    attribution_token = set_run_attribution(RunAttribution(user_id="svc-key"))
    probe_token = probe.set("submitter-value")
    try:
        out = await ops.submit_run("alpha", {"x": 1})
    finally:
        probe.reset(probe_token)
        reset_run_attribution(attribution_token)
        reset_request_secret_capability(secret_token)
        reset_execution_identity(id_token)
    await _drain()

    assert seen["probe"] == "default"  # the submitter ContextVar did not leak into the fresh root
    assert seen["identity"] == "svc-key"  # the execution identity was captured and rebound
    assert seen["secret"] is True  # the secret-read capability was captured and rebound
    assert seen["attribution"] == "svc-key"  # the run attribution was captured and rebound
    assert seen["acting"][0] == "svc-key"  # the acting principal is the captured one
    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "succeeded"


async def test_a_background_submit_has_the_acting_value_of_its_submitter(wired):
    from tai42_contract.access_control import acting_identity

    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import CallerIdentity

    tools = wired.install()
    seen: list[str | None] = []

    async def _run_tool(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        seen.append(acting_identity())
        return {"ok": 1}

    tools.run_tool = _run_tool
    submitted_as: list[str | None] = []
    for name in ("alice", "bob"):
        with execution_identity_scope(CallerIdentity(user_id=name, principal=name, key_fingerprint="")):
            submitted_as.append(acting_identity())
            await ops.submit_run("alpha", {"x": 1})
        await _drain()

    assert seen == submitted_as
    assert None not in seen
    assert len(set(seen)) == 2


async def test_background_submit_of_a_user_parking_tool_records_the_suspended_sentinel(wired):
    # A background submit whose tool parks on USER asks alone (no caller ask) records a PARKED
    # terminal carrying the full suspended sentinel — the SAME shape a poller reads off the sync
    # door, never a succeeded record over an unfinished run. GENERIC: any parking tool.
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="i-detached")
    out = await ops.submit_run("alpha", {"x": 1})
    await _drain()

    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "parked"
    # No caller ask: ``caller_interaction_ids`` is empty, so a poller's submitter knows the park is
    # answered out of band (a user answer), not through ``resume_parked``.
    assert json.loads(record["result"]) == {
        "kind": "parked",
        "suspended": {
            "interaction_id": "i-detached",
            "expiry_at": None,
            "resume_owner": None,
            "interaction_ids": ["i-detached"],
            "caller_interaction_ids": [],
        },
    }


async def test_background_submit_of_a_caller_asking_tool_records_the_ask_entries(wired):
    # A background submit whose tool asks its CALLER records a PARKED terminal whose result is the
    # ask entries — the SAME ``{"asks": [...]}`` shape the sync door returns — so a poller sees the
    # question and answers it through ``resume_parked`` on the submit's subject.
    ifake, istore = _wire_interactions_store(wired.monkeypatch)
    await _seed_caller_ask(istore, ifake, "c1")
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])
    out = await ops.submit_run("alpha", {}, subject=_SUBJECT)
    await _drain()

    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "parked"
    answer = json.loads(record["result"])
    assert list(answer) == ["kind", "asks", "suspended"]
    assert answer["kind"] == "asks"
    assert [entry["id"] for entry in answer["asks"]] == ["c1"]
    assert answer["asks"][0]["to"] == "caller"
    assert answer["asks"][0]["question"] == "proceed?"


async def test_background_parked_ask_entries_carry_no_null_keys(wired):
    # The parked record's ask entries list only their set fields: an unset optional field is absent,
    # never a null key — the same entry shape the sync door answers.
    ifake, istore = _wire_interactions_store(wired.monkeypatch)
    await _seed_caller_ask(istore, ifake, "c1")
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])
    out = await ops.submit_run("alpha", {}, subject=_SUBJECT)
    await _drain()

    record = await wired.store.get_run(wired.fake, out["run_id"])
    (entry,) = json.loads(record["result"])["asks"]
    assert [key for key, value in entry.items() if value is None] == []
    assert {"id", "status", "to", "question", "answer_format"} <= entry.keys()


async def test_hook_run_recorded_of_a_caller_asking_tool_records_the_ask_entries(wired):
    # The inline hook/trigger path (``run_recorded`` → the ``propagate_failure`` supervisor, which
    # runs INSIDE the hook door's own visit) records the SAME park answer: a caller-ask park carries
    # the ask entries, read back over the fire's own ambient subject context.
    ifake, istore = _wire_interactions_store(wired.monkeypatch)
    await _seed_caller_ask(istore, ifake, "c1")
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])

    with state_context(
        StateContext(door="api:conversations-messages", candidates=_CANDIDATES, thread=None, actor="u-1")
    ):
        await ops.run_recorded("alpha", {}, crash_resume_eligible=False)

    entries = await ops.list_tool_runs("alpha")
    assert [entry["status"] for entry in entries] == ["parked"]
    record = await wired.store.get_run(wired.fake, entries[0]["run_id"])
    answer = json.loads(record["result"])
    assert list(answer) == ["kind", "asks", "suspended"]
    assert answer["kind"] == "asks"
    assert [entry["id"] for entry in answer["asks"]] == ["c1"]
    assert answer["asks"][0]["to"] == "caller"


async def test_hook_run_recorded_of_a_user_parking_tool_records_the_suspended_sentinel(wired):
    # The inline hook/trigger path of a USER-only park records the same suspended sentinel the
    # submit door does: ``caller_interaction_ids`` empty, no store lookup needed.
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="u-hook")

    with state_context(
        StateContext(door="api:conversations-messages", candidates=_CANDIDATES, thread=None, actor="u-1")
    ):
        await ops.run_recorded("alpha", {}, crash_resume_eligible=False)

    entries = await ops.list_tool_runs("alpha")
    assert [entry["status"] for entry in entries] == ["parked"]
    record = await wired.store.get_run(wired.fake, entries[0]["run_id"])
    assert json.loads(record["result"]) == {
        "kind": "parked",
        "suspended": {
            "interaction_id": "u-hook",
            "expiry_at": None,
            "resume_owner": None,
            "interaction_ids": ["u-hook"],
            "caller_interaction_ids": [],
        },
    }


async def test_hook_run_recorded_of_a_failed_terminal_records_the_outcome_and_re_raises(wired):
    # The inline hook/trigger path records the failed terminal's outcome whole on the record, then
    # re-raises the ORIGINAL failure to its caller (``propagate_failure``). ``get_run`` (the operation the
    # HTTP route and the projected ``get_run`` tool serve) reads the outcome back.
    tools = wired.install()
    failure = RunTerminalFailed({"reason": "stopped", "items": [1, 2]})

    async def _raise(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        raise failure

    tools.run_tool = _raise
    with pytest.raises(RunTerminalFailed) as raised:
        await ops.run_recorded("alpha", {}, crash_resume_eligible=False)
    assert raised.value is failure

    entries = await ops.list_tool_runs("alpha")
    assert [entry["status"] for entry in entries] == ["failed"]
    view = await ops.get_run(entries[0]["run_id"])
    assert view["status"] == "failed"
    assert view["error"] == "tool run failed"
    assert view["outcome"] == {"reason": "stopped", "items": [1, 2]}


@pytest.fixture
async def refusing_tool(wired):
    """The name of a tool of the real app that answers a failed call's result of the kind ``unavailable``."""
    set_access_control(wired.monkeypatch, enable=False)
    payload = json.dumps({"code": "down", "message": "the relay is down", "error_kind": "unavailable"})
    async with instance.app.app_context(Manifest.model_validate({})):

        @instance.app.tools.tool(force=True)
        async def refusing_probe() -> ToolResult:
            """Answer a failed call's result."""
            text = f"{CONNECTOR_ERROR_PREFIX}{payload}"
            return ToolResult(content=[TextContent(type="text", text=text)], is_error=True)

        yield "refusing_probe"


async def test_a_submitted_tool_that_answers_an_error_result_is_recorded_failed_with_its_text(wired, refusing_tool):
    out = await ops.submit_run(refusing_tool, {})
    await _drain()

    view = await ops.get_run(out["run_id"])
    assert (view["status"], view.get("error")) == ("failed", "the relay is down")
    assert "result" not in view


async def test_a_recorded_run_whose_tool_answers_an_error_result_fails_and_raises_the_failure(wired, refusing_tool):
    with pytest.raises(FailedCallResultError, match=r"^the relay is down$") as raised:
        await ops.run_recorded(refusing_tool, {}, crash_resume_eligible=False)
    assert error_kind(raised.value) is ErrorKind.UNAVAILABLE

    [entry] = await ops.list_tool_runs(refusing_tool)
    view = await ops.get_run(entry["run_id"])
    assert (view["status"], view.get("error")) == ("failed", "the relay is down")
    assert "result" not in view


async def test_an_unrecorded_run_whose_tool_answers_an_error_result_raises_the_failure(wired, refusing_tool):
    wired.monkeypatch.delenv("TAI_TOOL_RUNS_REDIS_URL")
    with pytest.raises(FailedCallResultError, match=r"^the relay is down$") as raised:
        await ops.run_recorded(refusing_tool, {}, crash_resume_eligible=False)
    assert error_kind(raised.value) is ErrorKind.UNAVAILABLE
    assert await wired.store.recent_run_ids(wired.fake, refusing_tool, 10) == []


async def test_crash_resume_re_drive_records_caller_asks_under_the_fires_own_subject(wired):
    # The crash-resume re-drive replays the recorded fire under the SAME subject the fire ran under
    # (its persisted ``state_context``), never the reader door's ambient one: a re-driven caller-
    # asking tool records a PARKED terminal carrying the ask entries, read back over that subject.
    from tai42_skeleton.operations.tool_runs import reconcile
    from tai42_skeleton.states.context import current_state_context

    ifake, istore = _wire_interactions_store(wired.monkeypatch)
    await _seed_caller_ask(istore, ifake, "c1")
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])
    seen: dict = {}
    original = tools.run_tool

    async def _capturing(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        ctx = current_state_context()
        seen["door"] = ctx.door if ctx is not None else None
        return await original(key, arguments, offload_sync=offload_sync, extras=extras)

    tools.run_tool = _capturing
    fire_context = StateContext(door="hook", candidates=_CANDIDATES, thread=None, actor="svc-key")
    record = {
        "tool_name": "alpha",
        "arguments": "{}",
        "extras": "{}",
        "state_context": json.dumps(fire_context.model_dump(mode="json")),
    }
    await reconcile._crash_resume("r-x", record)

    entries = await ops.list_tool_runs("alpha")
    assert [entry["status"] for entry in entries] == ["parked"]
    answer = json.loads((await wired.store.get_run(wired.fake, entries[0]["run_id"]))["result"])
    assert list(answer) == ["kind", "asks", "suspended"]
    assert answer["kind"] == "asks"
    assert [entry["id"] for entry in answer["asks"]] == ["c1"]
    assert answer["asks"][0]["to"] == "caller"
    # The deposited context is the FIRE's hook door, never the reader door's ambient one.
    assert seen["door"] == "hook"


@pytest.mark.parametrize("started_by", ["submit", "hook", "re-drive"])
async def test_a_background_run_without_a_subject_records_its_caller_ask_with_the_question(wired, started_by):
    from tai42_skeleton.operations.tool_runs import reconcile

    ifake, istore = _wire_interactions_store(wired.monkeypatch)
    await _seed_caller_ask(istore, ifake, "c1", candidates=None)
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])
    fire_context = StateContext(door="hook", candidates=None, thread=None, actor="svc-key")
    if started_by == "submit":
        await ops.submit_run("alpha", {})
        await _drain()
    elif started_by == "hook":
        with state_context(fire_context):
            await ops.run_recorded("alpha", {}, crash_resume_eligible=False)
    else:
        stored_context = json.dumps(fire_context.model_dump(mode="json"))
        record = {"tool_name": "alpha", "arguments": "{}", "extras": "{}", "state_context": stored_context}
        await reconcile._crash_resume("r-x", record)

    [entry] = await ops.list_tool_runs("alpha")
    assert entry["status"] == "parked"
    answer = json.loads((await wired.store.get_run(wired.fake, entry["run_id"]))["result"])
    assert answer["kind"] == "asks"
    assert [(ask["id"], ask["question"]) for ask in answer["asks"]] == [("c1", "proceed?")]


async def test_crash_resume_re_drive_of_a_failed_terminal_records_the_outcome(wired):
    # The re-drive enters the same terminal-record shaping as the fire it replays: a run that reaches a
    # failed terminal records the plain message and the outcome whole, and the raise reaches the caller.
    from tai42_skeleton.operations.tool_runs import reconcile

    tools = wired.install()

    async def _raise(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        raise RunTerminalFailed({"reason": "aborted"})

    tools.run_tool = _raise
    fire_context = StateContext(door="hook", candidates=None, thread=None, actor="svc-key")
    record = {
        "tool_name": "alpha",
        "arguments": "{}",
        "extras": "{}",
        "state_context": json.dumps(fire_context.model_dump(mode="json")),
    }
    with pytest.raises(RunTerminalFailed):
        await reconcile._crash_resume("r-x", record)

    entries = await ops.list_tool_runs("alpha")
    assert [entry["status"] for entry in entries] == ["failed"]
    view = await ops.get_run(entries[0]["run_id"])
    assert view["error"] == "tool run failed"
    assert view["outcome"] == {"reason": "aborted"}


async def test_crash_resume_re_drive_records_the_suspended_sentinel_for_a_user_park(wired):
    # A re-driven tool that parks on USER asks alone records the full suspended sentinel — the same
    # shape the sync door returns — under the re-driven fire's subject.
    from tai42_skeleton.operations.tool_runs import reconcile

    _wire_interactions_store(wired.monkeypatch)
    tools = wired.install()
    tools.result = SuspendedInteraction(interaction_id="i-detached")
    fire_context = StateContext(door="hook", candidates=_CANDIDATES, thread=None)
    record = {
        "tool_name": "alpha",
        "arguments": "{}",
        "extras": "{}",
        "state_context": json.dumps(fire_context.model_dump(mode="json")),
    }
    await reconcile._crash_resume("r-y", record)

    entries = await ops.list_tool_runs("alpha")
    assert [entry["status"] for entry in entries] == ["parked"]
    result = json.loads((await wired.store.get_run(wired.fake, entries[0]["run_id"]))["result"])
    assert result == {
        "kind": "parked",
        "suspended": {
            "interaction_id": "i-detached",
            "expiry_at": None,
            "resume_owner": None,
            "interaction_ids": ["i-detached"],
            "caller_interaction_ids": [],
        },
    }


async def test_crash_resume_skips_a_record_with_no_stored_context(wired, caplog):
    # A record with no stored context has no door to re-drive under: the re-drive is skipped loudly
    # and nothing runs under the reconciling reader's context.
    from tai42_skeleton.operations.tool_runs import reconcile

    tools = wired.install()
    record = {"tool_name": "alpha", "arguments": "{}", "extras": "{}"}
    with caplog.at_level(logging.ERROR):
        await asyncio.create_task(reconcile._crash_resume("r-z", record), context=contextvars.Context())

    assert tools.calls == []
    assert "unreadable or missing arguments/extras/context blob" in caplog.text
    assert await ops.list_tool_runs("alpha") == []


async def test_background_submit_of_a_crash_resume_tool_is_redriven_with_the_park_indexed(wired, as_the_platform):
    # A crash-resume-declared tool submitted in the BACKGROUND is a detached record: it goes through
    # the SAME shared create seam the hook door does, so the submit record carries the crash-resume
    # flag, its arguments/extras, and the subject context rebuilt from the submitted ``StateSubject``.
    # When the supervisor dies before the tool finishes (here: it never ran its terminal write), the
    # liveness->lost reconciler re-drives the run FROM SCRATCH under that subject, so the re-driven
    # caller-asking tool's park indexes under the same subject a poller answers on. Before the shared
    # seam the submit record stored none of these — so it reconciled to ``lost`` and was NEVER
    # re-driven.
    ifake, istore = _wire_interactions_store(wired.monkeypatch)
    await _seed_caller_ask(istore, ifake, "c1")
    tools = wired.install()

    async def _get_crash_resume_tool(key):
        # The generic crash-resume flag on the tool's registration meta (names no consumer).
        return SimpleNamespace(name=key, meta={"tai42/crash_resume": True})

    tools.get_tool = _get_crash_resume_tool
    tools.result = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])

    # The crash: the record is created but its supervisor never completes its terminal write.
    wired.monkeypatch.setattr(ops.supervisor, "_spawn_supervisor", lambda *a, **k: None)
    out = await ops.submit_run("alpha", {"x": 1}, subject=_SUBJECT)
    run_id = out["run_id"]

    # The submit record now carries the crash-resume fields the re-drive reads.
    record = await wired.store.get_run(wired.fake, run_id)
    assert record["crash_resume"] == "1"
    assert json.loads(record["arguments"]) == {"x": 1}
    stored_context = json.loads(record["state_context"])
    assert stored_context["door"] == API_TOOLS_DOOR.name
    assert stored_context["candidates"]["by_kind"] == {"person": "pA"}

    # The supervisor's liveness key lapses (the crash), so the GET-by-id reconcile door marks the
    # record lost AND re-dispatches the crash-resume re-drive.
    wired.fake.advance(wired.settings.liveness_ttl_seconds + 1)
    view = await ops.get_run(run_id)
    assert view["status"] == "lost"
    await _drain()

    # The re-driven run is a NEW parked record carrying the caller-ask entries, read back over the
    # submit's subject — the proof the state context was replayed and the park indexed.
    entries = await ops.list_tool_runs("alpha")
    statuses = sorted(entry["status"] for entry in entries)
    assert statuses == ["lost", "parked"]
    parked = next(entry for entry in entries if entry["status"] == "parked")
    answer = json.loads((await wired.store.get_run(wired.fake, parked["run_id"]))["result"])
    assert list(answer) == ["kind", "asks", "suspended"]
    assert answer["kind"] == "asks"
    assert [entry["id"] for entry in answer["asks"]] == ["c1"]
    assert answer["asks"][0]["to"] == "caller"


@refused_characters
async def test_a_failed_run_is_recorded_with_the_characters_a_store_refuses_replaced_in_its_error(wired, text, held):
    tools = wired.install()

    async def _fails(*args, **kwargs):
        raise RuntimeError(text)

    tools.run_tool = _fails
    async with aioredis.FakeRedis(decode_responses=True) as redis:
        wired.monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(redis))
        out = await ops.submit_run("alpha", {})
        await _drain()
        record = await wired.store.get_run(redis, out["run_id"])
    assert (record["status"], record["error"]) == ("failed", held)


@textless_errors
async def test_a_run_that_failed_with_an_error_that_gives_no_text_ends_failed(wired, error):
    tools = wired.install()

    async def _fails(*args, **kwargs):
        raise error

    tools.run_tool = _fails
    out = await ops.submit_run("alpha", {})
    await _drain()
    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert (record["status"], record["error"]) == ("failed", type(error).__name__)


async def test_background_submit_of_an_unencodable_result_records_failed_read_at_the_poll(wired):
    # A tool whose result cannot be JSON-encoded is refused at the dispatch seam with the named
    # ``ToolResultEncodingError``; the background supervisor's terminal-write path records the run
    # ``failed`` with that message, read cleanly at the poll door — never a 500 at the poll read.
    from tai42_skeleton.tools.run_value import ToolResultEncodingError

    tools = wired.install()

    async def _raise(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        raise ToolResultEncodingError(key, "$.token")

    tools.run_tool = _raise
    out = await ops.submit_run("alpha", {})
    await _drain()

    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "failed"
    assert "alpha" in record["error"]
    assert "$.token" in record["error"]


async def test_background_run_masks_wrapped_secrets_in_the_stored_record(wired):
    # A background run has no live-caller door: a wrapped secret in the result is
    # masked to the placeholder before it lands in the durable record.
    tools = wired.install()
    tools.result = {"token": SecretValue("tok-4242-xyzzy")}
    out = await ops.submit_run("alpha", {})
    await _drain()

    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "succeeded"
    assert json.loads(record["result"]) == {"token": "[secret]"}
    # The real secret never reaches the persisted record JSON.
    assert "tok-4242-xyzzy" not in record["result"]


async def test_background_run_of_a_secret_preset_masks_the_real_secret_in_the_record(wired, as_the_platform):
    # A PRESET run by name through the in-process dispatch: its base's wrapped secret
    # reaches the background recorder wrapped, so the durable record carries the placeholder, never the real secret.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["vault"]}]}
    )
    async with app.app_context(manifest):
        await app.preset_manager.register("acme_vault", "vault", {"account": "acme"}, [], "Acme vault")
        try:
            out = await ops.submit_run("acme_vault", {})
            await _drain()

            record = await wired.store.get_run(wired.fake, out["run_id"])
            assert record["status"] == "succeeded"
            assert json.loads(record["result"]) == {"account": "acme", "token": "[secret]"}
            # The real secret never reaches the persisted record JSON.
            assert "tok-acme" not in record["result"]
        finally:
            await app.preset_manager.remove("acme_vault")


async def test_background_run_of_an_env_reference_preset_masks_the_resolved_secret(wired, as_the_platform):
    # A preset baking a ``!ENV ${VAR}`` reference into its fixed_kwargs resolves the
    # variable to a wrapped ``SecretValue`` at bind and forwards it to the base tool;
    # a background run of that preset records the masked placeholder, never the resolved
    # value, in the durable tool-run record.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    resolved = "resolved-ref-credential"
    wired.monkeypatch.setenv("PRESET_RECORD_REF_VAR", resolved)
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["payload_tool"]}]}
    )
    async with app.app_context(manifest):
        await app.preset_manager.register(
            "ref_payload",
            "payload_tool",
            {"payload": {"token": "!ENV ${PRESET_RECORD_REF_VAR}"}},
            [],
            "Ref payload",
        )
        try:
            out = await ops.submit_run("ref_payload", {})
            await _drain()

            record = await wired.store.get_run(wired.fake, out["run_id"])
            assert record["status"] == "succeeded"
            assert json.loads(record["result"]) == {"payload": {"token": "[secret]"}, "tag": "t"}
            # The resolved value never reaches the persisted record JSON.
            assert resolved not in record["result"]
        finally:
            await app.preset_manager.remove("ref_payload")


async def test_background_run_of_a_secret_preset_schema_failure_redacts_the_record_error(wired, as_the_platform):
    # A secret preset whose output_schema the REAL value violates: the guard raises,
    # the background recorder persists the failure — but the durable ``error`` text must
    # carry only the redacted judgement (json path), never the real token the schema
    # judged. A verbatim jsonschema message would leak ``tok-x`` into the record.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    schema = {
        "type": "object",
        "properties": {"account": {"type": "string"}, "token": {"type": "string", "minLength": 6}},
        "required": ["account", "token"],
    }
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["vault"]}]}
    )
    async with app.app_context(manifest):
        await app.preset_manager.register("x_vault", "vault", {"account": "x"}, [], "Short vault", output_schema=schema)
        try:
            out = await ops.submit_run("x_vault", {})
            await _drain()

            record = await wired.store.get_run(wired.fake, out["run_id"])
            assert record["status"] == "failed"
            # The redacted judgement keeps the json path...
            assert "$.token" in record["error"]
            # ...but the real token never reaches the persisted record.
            assert "tok-x" not in record["error"]
        finally:
            await app.preset_manager.remove("x_vault")


async def test_run_binds_its_run_id_as_interaction_origin(wired):
    # The supervisor binds the run's id as the interaction origin for the tool body,
    # so a question the tool raises through ask is attributed to the run. The
    # binding lives on the run's own context and is released with the run.
    from tai42_skeleton.interactions.origin import get_interaction_origin

    tools = wired.install()
    seen: dict[str, str | None] = {}

    async def _run_tool(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        seen["origin"] = get_interaction_origin()
        return {"ok": 1}

    tools.run_tool = _run_tool
    out = await ops.submit_run("alpha", {})
    await _drain()
    assert seen["origin"] == out["run_id"]
    assert get_interaction_origin() is None


async def test_submit_authorizes_the_submitted_tool_before_recording(wired):
    # The submitted tool is authorized against the live caller — with its exact arguments —
    # before a slot is reserved or a record is written.
    wired.install(registered={"alpha"})
    seen: list[tuple] = []

    async def _spy(tool_name, arguments):
        seen.append((tool_name, dict(arguments)))

    wired.monkeypatch.setattr(ops, "authorize_submitted_tool", _spy)
    await ops.submit_run("alpha", {"x": 2})
    assert seen == [("alpha", {"x": 2})]
    await _drain()


async def test_submit_denied_tool_is_refused_before_any_record(wired):
    # A denial from the submitted-tool authorization is the caller's 403, raised before any
    # slot is reserved, record written, or supervisor spawned.
    wired.install(registered={"write_env"})

    async def _deny(tool_name, arguments):
        raise PermissionDeniedError("access denied: POST /api/config/env is not permitted")

    wired.monkeypatch.setattr(ops, "authorize_submitted_tool", _deny)
    with pytest.raises(PermissionDeniedError, match="not permitted"):
        await ops.submit_run("write_env", {"k": "v"})
    assert list(ops._SUPERVISORS) == []
    assert ops._ACTIVE_RUNS == 0


async def test_submit_unknown_tool_raises_not_found_before_any_record(wired):
    wired.install(registered={"alpha"})
    with pytest.raises(NotFoundError, match="unknown tool: nope"):
        await ops.submit_run("nope", {})
    assert list(ops._SUPERVISORS) == []


async def test_a_submit_of_a_tool_out_of_the_caller_s_view_is_answered_as_an_unknown_one(wired):
    # Refused in the one answer before the tool's authorization is asked, so nothing says that the name exists.
    wired.install(registered={"alpha", "hers"})
    asked: list[str] = []

    async def _asked(tool_name, _arguments):
        asked.append(tool_name)

    async def _own_view(_app, names):
        return set(names) - {"hers"}

    wired.monkeypatch.setattr(ops, "authorize_submitted_tool", _asked)
    wired.monkeypatch.setattr(doors, "own_view", _own_view)
    with pytest.raises(NotFoundError, match=r"^unknown tool: hers$"):
        await ops.submit_run("hers", {})
    assert asked == []
    assert list(ops._SUPERVISORS) == []
    assert await ops.list_tool_runs("hers") == []


async def test_submit_at_capacity_raises_unavailable(wired):
    wired.install(registered={"slow"})
    wired.monkeypatch.setattr(ops, "tool_runs_settings", lambda: ToolRunsSettings(max_concurrent_runs=1))
    wired.monkeypatch.setattr(ops, "_ACTIVE_RUNS", 1)  # the only slot is taken
    with pytest.raises(UnavailableError, match="tool-run capacity reached"):
        await ops.submit_run("slow", {})


async def test_get_run_unknown_raises_not_found(wired):
    with pytest.raises(NotFoundError, match="not found"):
        await ops.get_run("does-not-exist")


async def test_get_run_returns_running_view(wired):
    await wired.store.create_run(
        wired.fake,
        "r1",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=wired.settings.result_ttl_seconds,
        liveness_ttl_seconds=wired.settings.liveness_ttl_seconds,
        recent_runs_limit=wired.settings.recent_runs_limit,
    )
    view = await ops.get_run("r1")
    assert view == {"run_id": "r1", "tool_name": "alpha", "status": "running", "started_at": "2026-01-01T00:00:00"}


async def test_list_tool_runs_empty_for_unknown_tool(wired):
    assert await ops.list_tool_runs("alpha") == []


async def test_list_tool_runs_returns_present_records(wired):
    await wired.store.create_run(
        wired.fake,
        "r1",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=wired.settings.result_ttl_seconds,
        liveness_ttl_seconds=wired.settings.liveness_ttl_seconds,
        recent_runs_limit=wired.settings.recent_runs_limit,
    )
    entries = await ops.list_tool_runs("alpha")
    assert [e["run_id"] for e in entries] == ["r1"]
    assert "result" not in entries[0]
    assert "error" not in entries[0]


async def test_full_view_carries_the_parsed_resumed_interactions(wired):
    # The terminal record's ``resumed_interactions`` field (a JSON-encoded id list) is
    # parsed back into the full GET view.
    await wired.store.create_run(
        wired.fake,
        "r1",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=wired.settings.result_ttl_seconds,
        liveness_ttl_seconds=wired.settings.liveness_ttl_seconds,
        recent_runs_limit=wired.settings.recent_runs_limit,
    )
    await wired.store.mark_terminal_if_running(
        wired.fake,
        "r1",
        {
            "status": "succeeded",
            "finished_at": "2026-01-01T00:01:00",
            "result": json.dumps({"ok": 1}),
            "resumed_interactions": json.dumps(["i-a", "i-b"]),
        },
        wired.settings.result_ttl_seconds,
    )
    view = await ops.get_run("r1")
    assert view["resumed_interactions"] == ["i-a", "i-b"]


async def test_list_view_omits_resumed_interactions(wired):
    # The trimmed list view stays id/tool/status/timestamps only — never the resumed list.
    await wired.store.create_run(
        wired.fake,
        "r1",
        "alpha",
        "2026-01-01T00:00:00",
        1.0,
        result_ttl_seconds=wired.settings.result_ttl_seconds,
        liveness_ttl_seconds=wired.settings.liveness_ttl_seconds,
        recent_runs_limit=wired.settings.recent_runs_limit,
    )
    await wired.store.mark_terminal_if_running(
        wired.fake,
        "r1",
        {
            "status": "succeeded",
            "finished_at": "2026-01-01T00:01:00",
            "result": json.dumps({"ok": 1}),
            "resumed_interactions": json.dumps(["i-a"]),
        },
        wired.settings.result_ttl_seconds,
    )
    entries = await ops.list_tool_runs("alpha")
    assert "resumed_interactions" not in entries[0]


class _HeldWriteRedis(FakeRedis):
    """A fake whose terminal write waits for ``release`` before it lands."""

    def __init__(self) -> None:
        super().__init__()
        self.writing = asyncio.Event()
        self.release = asyncio.Event()

    async def eval(self, script: str, numkeys: int, *keys_and_args: object) -> int:
        self.writing.set()
        await park_until(self.release)
        return await super().eval(script, numkeys, *keys_and_args)


@pytest.fixture
def held_write(wired) -> _HeldWriteRedis:
    """The wired surface over a store whose terminal write is held."""
    held = _HeldWriteRedis()
    wired.monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(held))
    return held


async def test_a_run_that_finished_as_the_server_stops_keeps_its_result(wired, held_write):
    tools = wired.install()
    tools.result = {"ok": True}
    run_id = (await ops.submit_run("alpha", {}))["run_id"]
    await asyncio.wait_for(held_write.writing.wait(), WAIT_TIMEOUT_S)
    (supervisor,) = ops._SUPERVISORS

    stopping = asyncio.create_task(ops.drain_supervisors(reason="the server is stopping"))
    await asyncio.sleep(0)
    supervisor.cancel("a second stop")
    await asyncio.sleep(0)
    held_write.release.set()
    await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)

    assert supervisor.cancelled()
    view = await ops.get_run(run_id)
    assert (view["status"], view["result"]) == ("succeeded", {"ok": True})


async def test_a_run_stopped_midway_records_why_whatever_cancels_it_again(wired, held_write):
    tools = wired.install()
    tools.gate = asyncio.Event()
    run_id = (await ops.submit_run("alpha", {}))["run_id"]
    await asyncio.sleep(0)
    (supervisor,) = ops._SUPERVISORS

    stopping = asyncio.create_task(ops.drain_supervisors(reason="the server is stopping"))
    await asyncio.wait_for(held_write.writing.wait(), WAIT_TIMEOUT_S)
    supervisor.cancel("a second stop")
    await asyncio.sleep(0)
    held_write.release.set()
    await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)

    assert supervisor.cancelled()
    view = await ops.get_run(run_id)
    assert (view["status"], view["error"]) == ("failed", "the server is stopping")


async def test_a_terminal_write_that_fails_under_a_stop_is_logged(wired, held_write, caplog):
    wired.install()

    async def _refused(*_: object) -> int:
        held_write.writing.set()
        await park_until(held_write.release)
        raise ConnectionError("the store is gone")

    held_write.eval = _refused
    run_id = (await ops.submit_run("alpha", {}))["run_id"]
    await asyncio.wait_for(held_write.writing.wait(), WAIT_TIMEOUT_S)
    stopping = asyncio.create_task(ops.drain_supervisors(reason="the server is stopping"))
    await asyncio.sleep(0)
    with caplog.at_level(logging.ERROR):
        held_write.release.set()
        await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)
    assert f"tool-run {run_id} (alpha) ended as succeeded but its terminal write failed" in caplog.text


async def test_a_run_longer_than_its_records_life_keeps_its_result_and_its_place_in_the_lists(wired):
    # Real time: the refresher keeps its cadence by ``asyncio.sleep``.
    settings = ToolRunsSettings(result_ttl_seconds=1, liveness_ttl_seconds=1)
    fake = FakeRedis(clock=time.monotonic)
    wired.monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(fake))
    wired.monkeypatch.setattr(ops, "tool_runs_settings", lambda: settings)
    tools = wired.install()
    tools.result = {"ok": True}
    tools.gate = asyncio.Event()
    with bound_caller_identity("svc-key", owner="alice"):
        run_id = (await ops.submit_run("alpha", {}))["run_id"]
        await asyncio.sleep(2.5)
        assert (await ops.get_run(run_id))["status"] == "running"
        tools.gate.set()
        await _drain()
        view = await ops.get_run(run_id)
        assert (view["status"], view["result"]) == ("succeeded", {"ok": True})
        assert [entry["run_id"] for entry in await ops.list_tool_runs("alpha")] == [run_id]
    assert await fake.zrevrange(wired.store.recent_key("alpha"), 0, -1) == [run_id]


async def test_a_runs_status_names_the_question_it_resumed_with_the_runs_list_on(wired):
    index = install_run_index_store(wired.monkeypatch, RecordingRunIndexStore())
    tools = wired.install()
    impl = SimpleNamespace(
        tools=tools,
        preset_manager=None,
        interactions=_interactions_double(),
        monitoring=MonitoringFacet(cast(Any, None)),
    )
    wired.monkeypatch.setattr(tai42_app, "_impl", impl)

    async def _resumes(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        async with record_outermost_run(
            kind="tool", door="tool-submit", principal=None, key=None, tool=key, preset=None, arguments=arguments
        ) as run:
            note_resumed_interaction("i-1")
            run.observe("done")
        return "done"

    tools.run_tool = _resumes
    run_id = (await ops.submit_run("alpha", {}))["run_id"]
    await _drain()

    assert (await ops.get_run(run_id))["resumed_interactions"] == ["i-1"]
    assert index.terminals[0]["resumed_interactions"] == ["i-1"]


def test_metadata_declares_the_tier1_destructive_submit_and_read_ops():
    submit = operation_metadata_of(ops.submit_run)
    assert submit.destructive is True
    assert submit.meta_executor is True  # a "run any tool by name" door — never MCP-projected
    assert submit.reload_gated is True
    # the store-unconfigured OFF gate adds NotSupportedError (501) beside the
    # capacity UnavailableError (503).
    assert set(submit.error_classes) == {BadRequestError, NotFoundError, NotSupportedError, UnavailableError}

    get = operation_metadata_of(ops.get_run)
    assert get.destructive is False
    assert get.meta_executor is False
    assert set(get.error_classes) == {ForbiddenError, NotFoundError}

    listing = operation_metadata_of(ops.list_tool_runs)
    assert listing.destructive is False
    assert listing.meta_executor is False
    assert set(listing.error_classes) == {BadRequestError}


# -- the store-unconfigured OFF gate ------------------------------------
# With no tool-run Redis the surface is honestly OFF. The gate reads the presence
# env fresh, so delenv-ing BOTH the feature var and the shared default (overriding
# the autouse setenv) forces it — and it fires BEFORE any registry/record work.


async def test_submit_off_when_store_unconfigured_raises_not_supported(monkeypatch):
    # Submit refuses up front with the named 501 code — no tool is authorized, no
    # slot reserved, no record written.
    monkeypatch.delenv("TAI_TOOL_RUNS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    with pytest.raises(NotSupportedError) as exc_info:
        await ops.submit_run("alpha", {"x": 1})
    assert exc_info.value.extra["code"] == "tool-runs-not-configured"


async def test_get_run_off_when_store_unconfigured_raises_not_found(monkeypatch):
    # With no store no run can exist — a 404 byte-identical to a genuine miss, so the
    # door is no oracle for the store's absence.
    monkeypatch.delenv("TAI_TOOL_RUNS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    with pytest.raises(NotFoundError, match="run 'abc' not found"):
        await ops.get_run("abc")


async def test_list_tool_runs_off_when_store_unconfigured_returns_empty(monkeypatch):
    # With no store the honest answer to "my runs of this tool" is the empty list.
    monkeypatch.delenv("TAI_TOOL_RUNS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    assert await ops.list_tool_runs("alpha") == []


# -- submit binds the caller's own execution identity ------------------------


class _IdentityReadingTools(RunnableTools):
    """A tools double whose run_tool records the execution identity it runs under —
    the detached supervisor copies the submitting context, so what this sees is what
    an async-parking tool would rebind its continuation as."""

    def __init__(self) -> None:
        super().__init__({"alpha"})
        self.seen_identities: list[object] = []

    async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        from tai42_skeleton.authz.execution_identity import get_execution_identity

        self.seen_identities.append(get_execution_identity())
        return await super().run_tool(key, arguments, offload_sync=offload_sync)


async def test_submit_carries_the_bound_identity_into_the_detached_run(wired):
    # The submit runs under the identity its door bound (the guard's, or a fire's); the spawned
    # supervisor inherits it — the seam an async-parking tool needs to rebind its continuation —
    # and the record is owned by that identity's key.
    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.execution_identity import get_execution_identity
    from tai42_skeleton.authz.identity import CallerIdentity

    tools = _IdentityReadingTools()
    _bind_impl(wired.monkeypatch, tools)
    bound = CallerIdentity(user_id="key-caller", principal="alice", key_fingerprint="fp-live")

    outer = get_execution_identity()
    with execution_identity_scope(bound):
        out = await ops.submit_run("alpha", {"x": 1})
    await _drain()

    assert tools.seen_identities == [bound]
    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert (record["principal"], record["key"]) == ("alice", "key-caller")
    # The submit request itself is released — the binding lives only in the copy.
    assert get_execution_identity() is outer


async def test_a_submit_with_no_caller_logged_in_is_refused_and_starts_no_run(wired_with_no_caller):
    tools = _IdentityReadingTools()
    _bind_impl(wired_with_no_caller.monkeypatch, tools)
    wired_with_no_caller.monkeypatch.setattr(ops, "request_identity", lambda: (None, False))

    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        await ops.submit_run("alpha", {"x": 1})
    await _drain()

    assert tools.seen_identities == []


async def test_a_background_submit_drains_its_subject_once_in_its_supervised_run(wired):
    from .._drain_spy import spy_on_drains, subject_key

    spy = spy_on_drains(wired.monkeypatch)
    tools = wired.install()
    tools.result = {"ok": 1}
    subject = StateSubject(target_kind="tool", target_name="alpha", kind="thread", key="t-1")
    out = await ops.submit_run("alpha", {"x": 2}, subject=subject)
    await _drain()
    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "succeeded"
    # One drain, at the supervised run's visit — in the detached supervisor task, not the submitter's.
    assert spy.keys == [[subject_key("tool", "alpha", "thread", "t-1")]]
    assert spy.tasks[0] is not asyncio.current_task()


async def test_a_background_run_of_a_turn_door_during_a_reload_records_the_refusal(wired):
    # A detached run whose tool hands a turn to the conversation bridge while a reload holds the
    # gate fails loudly: the turn admission refuses with the retriable ``unavailable`` kind before
    # anything is written, and the run's record is ``failed`` with the reload refusal as its error.
    from tai42_contract.errors import ErrorKind, ServerReloadingError, error_kind

    from tai42_skeleton.app.reload_gate import REJECT_MESSAGE
    from tai42_skeleton.conversations.turn import admission, api_door

    wired.monkeypatch.setattr(admission, "reload_gate", SimpleNamespace(reloading=True))
    tools = wired.install()
    raised: list[BaseException] = []

    async def _never_connected() -> bool:
        return False

    async def _turn_door_tool(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False):
        try:
            return await api_door.submit_api_message(
                "synthetic-route", "user-1", "hello", "caller-1", 0, client_connected=_never_connected
            )
        except ServerReloadingError as exc:
            raised.append(exc)
            raise

    tools.run_tool = _turn_door_tool
    out = await ops.submit_run("alpha", {})
    await _drain()

    (exc,) = raised
    assert error_kind(exc) is ErrorKind.UNAVAILABLE
    record = await wired.store.get_run(wired.fake, out["run_id"])
    assert record["status"] == "failed"
    assert record["error"] == REJECT_MESSAGE
