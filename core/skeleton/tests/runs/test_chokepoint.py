"""The runs-index lifecycle chokepoint: the START/terminal write pair, the outcome
decision (success / error / parked / aborted), trace-id capture + backfill, the
lifecycle-correlation ``interaction_id`` (a park's sentinel id at the terminal write,
the ambient resume origin at START), the resumed-interaction collector (every id a
visit resumes/takes under the run's span rolled up to the terminal write), the row's
identity (kind, door, principal, key, preset), the attempts, and the two safety postures
(store OFF, and a store failure never breaking the run).

Drives ``record_outermost_run`` directly with a spy store — the dispatch scope that decides
WHICH dispatches enter it (the outermost alone) is covered by
``tests/presets/test_run_index_chokepoint.py`` through the real ``run_tool``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager
from functools import partial
from typing import Any

import anyio
import pytest
from tai42_contract.interactions import ResumeBuffered, ResumeHandedOff, SuspendedInteraction
from tai42_contract.monitoring import (
    MonitoringLevel,
    RunAttribution,
    SpanKind,
    TokenUsage,
    TraceContext,
    ambient_trace_context,
    get_ambient_trace_context,
)
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import report_dispatch_usage
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.monitoring import RunTraceRoot
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

import tai42_skeleton.runs.chokepoint as chokepoint
from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.monitoring import reset_monitoring
from tai42_skeleton.runs.chokepoint import RunRecord, record_outermost_run, resume_origin, summed_usage
from tai42_skeleton.settings.turn import TurnSettings
from tai42_skeleton.tools import turn_budget as turn_budget_module
from tai42_skeleton.tools.attribution import run_attribution

from .._fakes.recording_monitoring import monitoring_app
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.undeclared_tool import declares_no_turn_timeout
from .._refused_characters import refused_characters

_PARENT = "b" * 16


def _record(
    preset: str, version: int, *, arguments: Mapping[str, Any] | None
) -> AbstractAsyncContextManager[RunRecord]:
    """The chokepoint around an outermost dispatch of preset ``preset`` at ``version`` through the ``mcp`` door."""
    return record_outermost_run(
        kind="tool", door="mcp", principal=None, key=None, tool=preset, preset=(preset, version), arguments=arguments
    )


@pytest.fixture(autouse=True)
def _bound_monitoring() -> Iterator[None]:
    with monitoring_app():
        yield


def _stub_lineage(monkeypatch, trace_id: str | None) -> None:
    """Steer the run's START lineage: the opener yields ``(trace_id, _PARENT)``, or ``None`` with no trace."""

    @contextmanager
    def _opener(*, input_: object) -> Iterator[RunTraceRoot]:
        context = None if trace_id is None else TraceContext(trace_id=trace_id, parent_span_id=_PARENT)
        yield RunTraceRoot(context, None, None)

    monkeypatch.setattr(chokepoint, "open_run_trace", _opener)


@pytest.fixture
def wire(monkeypatch):
    """Install a spy store + a chosen run lineage, with the store forced ON."""

    def _install(*, store: RecordingRunIndexStore, trace_id: str | None = None, configured: bool = True):
        install_run_index_store(monkeypatch, store, configured=configured)
        _stub_lineage(monkeypatch, trace_id)
        monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: trace_id)
        return store

    return _install


async def test_success_records_start_and_terminal(wire):
    store = wire(store=RecordingRunIndexStore(), trace_id="trace-1")
    async with _record("weather", 4, arguments={}) as run:
        run.observe("a plain result")
    assert len(store.starts) == 1
    assert (store.starts[0]["tool_name"], store.starts[0]["preset_name"]) == ("weather", "weather")
    assert store.starts[0]["preset_version"] == 4
    assert store.starts[0]["trace_id"] == "trace-1"
    assert len(store.terminals) == 1
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("success", None)
    assert store.terminals[0]["run_id"] == store.starts[0]["run_id"]


async def test_the_row_carries_the_run_kind_door_principal_and_key_and_the_handle_its_id(wire):
    store = wire(store=RecordingRunIndexStore())
    async with record_outermost_run(
        kind="model-call", door="api:tools", principal="alice", key="k-1", tool="summarize", preset=None, arguments={}
    ) as run:
        run.observe("ok")
    start = store.starts[0]
    assert (start["kind"], start["door"], start["principal"], start["key"]) == (
        "model-call",
        "api:tools",
        "alice",
        "k-1",
    )
    assert (start["tool_name"], start["preset_name"], start["preset_version"]) == ("summarize", None, None)
    assert run.run_id == start["run_id"]


async def test_the_ambient_attribution_fills_no_identity_of_the_row(wire):
    store = wire(store=RecordingRunIndexStore())
    with run_attribution(RunAttribution(user_id="person-7", session_id="thread-3")):
        async with _record("wx", 1, arguments={}) as run:
            run.observe("ok")
    assert store.starts[0]["principal"] is None
    assert "session_id" not in store.starts[0]


async def test_the_terminal_write_carries_each_attempt_in_order(wire):
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        run.note_attempt({"attempt": 1, "outcome": "error", "error_kind": "transient", "retried": True})
        run.note_attempt({"attempt": 2, "outcome": "success"})
        run.observe("ok")
    assert store.terminals[0]["attempts"] == [
        {"attempt": 1, "outcome": "error", "error_kind": "transient", "retried": True},
        {"attempt": 2, "outcome": "success"},
    ]


async def test_parked_result_records_parked(wire):
    store = wire(store=RecordingRunIndexStore())
    parked = SuspendedInteraction(interaction_id="i1", expiry_at=None)
    async with _record("wx", 1, arguments={}) as run:
        run.observe(parked)
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("parked", None)


@pytest.mark.parametrize("signal", [ResumeBuffered(remaining_ids=["r1", "r2"]), ResumeHandedOff()])
async def test_a_resume_with_no_end_records_parked_with_no_interaction_id(wire, signal):
    # A resume that answered one ask and left its siblings open: the run stays parked, and the
    # still-open ids are not a park this dispatch raised, so the terminal write carries no id.
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        run.observe(signal)
    assert store.terminals[0]["outcome"] == "parked"
    assert store.terminals[0]["interaction_id"] is None


@pytest.mark.parametrize(
    ("raised", "text"), [(ValueError("boom"), "boom"), (ValueError(), "ValueError")], ids=["text", "no text"]
)
async def test_exception_records_error_with_its_text_and_propagates(wire, raised, text):
    store = wire(store=RecordingRunIndexStore())
    with pytest.raises(ValueError) as caught:  # noqa: PT011 - one case raises with no text; the raised instance is compared below
        async with _record("wx", 1, arguments={}):
            raise raised
    assert caught.value is raised
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("error", text)


@refused_characters
async def test_an_error_text_the_row_refuses_is_recorded_with_those_characters_replaced(wire, text, held):
    store = wire(store=RecordingRunIndexStore())
    with pytest.raises(ValueError, match=re.escape(text)) as caught:
        async with _record("wx", 1, arguments={}):
            raise ValueError(text)
    assert str(caught.value) == text
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("error", held)


@refused_characters
async def test_a_failed_call_s_result_is_recorded_as_an_error_with_its_text(wire, text, held):
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        run.observe({"isError": True}, error=text)
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("error", held)


async def test_a_cancellation_after_a_failed_call_s_result_records_aborted_with_no_error(wire):
    store = wire(store=RecordingRunIndexStore())

    async def body() -> None:
        async with _record("wx", 1, arguments={}) as run:
            run.observe({"isError": True}, error="upstream down")
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await body()
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("aborted", None)


async def test_cancellation_records_aborted_and_propagates(wire):
    # Cancelled is NOT failed: a ``CancelledError`` escaping the body records the
    # distinct terminal ``aborted`` — and the cancellation still propagates untouched.
    store = wire(store=RecordingRunIndexStore())
    with pytest.raises(asyncio.CancelledError):
        async with _record("wx", 1, arguments={}):
            raise asyncio.CancelledError("the caller left")
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("aborted", None)


async def test_real_task_cancellation_records_aborted_then_cancels(wire):
    # A REAL ``task.cancel()`` mid-body: the row still ends ``aborted`` and the task ends cancelled.
    store = wire(store=RecordingRunIndexStore())

    async def body() -> None:
        async with _record("wx", 1, arguments={}):
            await asyncio.sleep(60)

    task = asyncio.create_task(body())
    await asyncio.sleep(0)  # let the START write land and the body reach the sleep
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.terminals[0]["outcome"] == "aborted"


class _HeldTerminalStore(RecordingRunIndexStore):
    """A spy whose terminal write waits for ``release`` before it is kept."""

    def __init__(self) -> None:
        super().__init__()
        self.writing = asyncio.Event()
        self.release = asyncio.Event()

    async def update_outcome(self, *args: Any, **kwargs: Any) -> None:
        self.writing.set()
        await park_until(self.release)
        await super().update_outcome(*args, **kwargs)


async def test_a_run_its_client_cancelled_ends_aborted_with_its_cost(wire):
    # An MCP client's cancel closes an anyio scope, which cancels every later await of the run again.
    store = _HeldTerminalStore()
    wire(store=store)
    started = asyncio.Event()
    scope = anyio.CancelScope()

    async def call() -> None:
        with scope:
            async with _record("wx", 1, arguments={}):
                report_dispatch_usage(TokenUsage(input_tokens=3, cost_usd=0.5))
                started.set()
                await asyncio.sleep(60)

    task = asyncio.create_task(call())
    await asyncio.wait_for(started.wait(), WAIT_TIMEOUT_S)
    scope.cancel()
    await asyncio.wait_for(store.writing.wait(), WAIT_TIMEOUT_S)
    await asyncio.sleep(0.01)
    store.release.set()
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert scope.cancelled_caught
    (terminal,) = store.terminals
    assert (terminal["outcome"], terminal["usage"].cost_usd, terminal["usage"].input_tokens) == ("aborted", 0.5, 3)


async def test_a_run_cancelled_while_its_end_is_written_keeps_its_outcome_and_ends_cancelled(wire):
    store = _HeldTerminalStore()
    wire(store=store)

    async def call() -> None:
        async with _record("wx", 1, arguments={}) as run:
            run.observe("ok")

    task = asyncio.create_task(call())
    await asyncio.wait_for(store.writing.wait(), WAIT_TIMEOUT_S)
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0)
    store.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert store.outcomes == ["success"]


async def _until_cut() -> None:
    await asyncio.Event().wait()


async def _until_cut_over_a_question(sensitive: bool) -> None:
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError as exc:
        turn_budget_module.mark_parked_question(exc, "i-1", "what is the code?", sensitive)
        raise


async def _until_cut_into_a_timeout() -> None:
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise TimeoutError("the wait ended") from None


_SPENT = "turn exceeded the 0.01s turn timeout"
_OVER_A_QUESTION = f"{_SPENT} while waiting on an unanswered question (interaction i-1): "


@pytest.mark.parametrize(
    ("body", "text"),
    [
        (_until_cut, _SPENT),
        (partial(_until_cut_over_a_question, False), f"{_OVER_A_QUESTION}what is the code?"),
        (partial(_until_cut_over_a_question, True), f"{_OVER_A_QUESTION}[sensitive question]"),
        (_until_cut_into_a_timeout, _SPENT),
    ],
    ids=["plain", "a question", "a sensitive question", "the cut raised as a timeout"],
)
async def test_a_run_its_turn_budget_cut_records_the_error_its_caller_gets(wire, monkeypatch, body, text):
    monkeypatch.setattr(turn_budget_module, "turn_settings", lambda: TurnSettings(timeout_seconds=0.01))
    store = wire(store=RecordingRunIndexStore())
    with pytest.raises(TurnTimeoutError) as caught:
        async with turn_budget_module.turn_budget("wx", declares_no_turn_timeout), _record("wx", 1, arguments={}):
            await body()
    assert str(caught.value) == text
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("error", text)


async def test_a_run_cancelled_before_its_turn_budget_is_spent_records_aborted(wire, monkeypatch):
    monkeypatch.setattr(turn_budget_module, "turn_settings", lambda: TurnSettings(timeout_seconds=3600))
    store = wire(store=RecordingRunIndexStore())
    with pytest.raises(asyncio.CancelledError):
        async with turn_budget_module.turn_budget("wx", declares_no_turn_timeout), _record("wx", 1, arguments={}):
            raise asyncio.CancelledError()
    assert store.terminals[0]["outcome"] == "aborted"


async def test_parked_terminal_write_carries_the_interaction_id(wire):
    # The park's ``SuspendedInteraction`` sentinel carries the lifecycle key: the
    # parked row's terminal write records it so the later resume row is joinable.
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        run.observe(SuspendedInteraction(interaction_id="i-park", expiry_at=None))
    assert store.terminals[0]["outcome"] == "parked"
    assert store.terminals[0]["interaction_id"] == "i-park"


async def test_resume_origin_is_recorded_at_start(wire):
    # A dispatch fired under the ambient resume-origin deposit (the continuation
    # drive's re-entry) records the origin interaction id on its START row — the
    # link back to the lifecycle it continues.
    store = wire(store=RecordingRunIndexStore())
    with resume_origin("i-origin"):
        async with _record("wx", 1, arguments={}) as run:
            run.observe("ok")
    assert store.starts[0]["interaction_id"] == "i-origin"


async def test_resume_buffered_continuation_keeps_its_resume_origin_at_start(wire):
    # A continuation fire that buffers one answer records its resume origin at START and writes
    # ``parked`` with no id of its own at the terminal, so the store keeps the origin.
    store = wire(store=RecordingRunIndexStore())
    with resume_origin("i-origin"):
        async with _record("wx", 1, arguments={}) as run:
            run.observe(ResumeBuffered(remaining_ids=["r1"]))
    assert store.starts[0]["interaction_id"] == "i-origin"
    assert store.terminals[0]["outcome"] == "parked"
    assert store.terminals[0]["interaction_id"] is None


async def test_a_resume_a_live_drive_turned_away_records_parked_and_propagates(wire):
    store = wire(store=RecordingRunIndexStore())
    turned_away = DriveInProgressError("thread-1", "step-1")

    async def resume() -> None:
        async with _record("wx", 1, arguments={}) as run:
            run.note_attempt({"attempt": 1, "outcome": "error"})
            report_dispatch_usage(TokenUsage(input_tokens=7, output_tokens=3))
            raise turned_away

    with pytest.raises(DriveInProgressError) as caught, resume_origin("i-origin"):
        await resume()
    assert caught.value is turned_away
    assert store.starts[0]["interaction_id"] == "i-origin"
    terminal = store.terminals[0]
    assert (terminal["outcome"], terminal["error"], terminal["interaction_id"]) == ("parked", None, None)
    assert terminal["attempts"] == [{"attempt": 1, "outcome": "error"}]
    assert (terminal["usage"].input_tokens, terminal["usage"].output_tokens) == (7, 3)


async def test_a_live_drive_met_outside_a_resume_records_error_with_its_text(wire):
    store = wire(store=RecordingRunIndexStore())
    turned_away = DriveInProgressError("thread-1", "step-1")
    with pytest.raises(DriveInProgressError):
        async with _record("wx", 1, arguments={}):
            raise turned_away
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("error", str(turned_away))


async def test_a_resume_that_raises_anything_else_records_error(wire):
    store = wire(store=RecordingRunIndexStore())
    with pytest.raises(ValueError, match="boom"), resume_origin("i-origin"):
        async with _record("wx", 1, arguments={}):
            raise ValueError("boom")
    assert (store.terminals[0]["outcome"], store.terminals[0]["error"]) == ("error", "boom")


async def test_no_correlation_available_is_null_never_an_error(wire):
    # Fail-safe: a plain dispatch (no park, no resume origin) carries NULL on both
    # writes — absence of a correlation is never an error.
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        run.observe("ok")
    assert store.starts[0]["interaction_id"] is None
    assert store.terminals[0]["interaction_id"] is None


async def test_trace_id_backfilled_when_absent_at_start(wire, monkeypatch):
    # No trace at start, a trace at the terminal write: the id is backfilled.
    store = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    _stub_lineage(monkeypatch, None)
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: "trace-late")
    async with _record("wx", 1, arguments={}) as run:
        run.observe("ok")
    assert store.starts[0]["trace_id"] is None
    assert store.terminals[0]["trace_id"] == "trace-late"


async def test_store_off_is_a_clean_no_op(wire):
    store = wire(store=RecordingRunIndexStore(), configured=False)
    async with _record("wx", 1, arguments={}) as run:
        run.observe("ok")
    assert store.starts == []
    assert store.terminals == []


async def test_start_failure_never_breaks_the_run(wire):
    # A failed START write degrades to an unrecorded run — the body still runs, no raise,
    # and no terminal write is attempted for a run that was never recorded.
    store = wire(store=RecordingRunIndexStore(start_error=True))
    ran = False
    async with _record("wx", 1, arguments={}) as run:
        ran = True
        run.observe("ok")
    assert ran is True
    assert store.terminals == []


async def test_start_failure_does_not_pollute_a_dispatch_error_context(wire):
    # A swallowed START error must NOT leak onto a dispatch exception's ``__context__``
    # (a yield-inside-except would chain it). The run's error must stay clean — the
    # secret-redaction invariants depend on it.
    wire(store=RecordingRunIndexStore(start_error=True))
    with pytest.raises(ValueError, match="body boom") as exc_info:
        async with _record("wx", 1, arguments={}):
            raise ValueError("body boom")
    assert exc_info.value.__context__ is None


async def test_terminal_write_failure_never_breaks_a_successful_run(wire):
    # A store/DB error on the terminal write is logged and swallowed: the CM exits
    # cleanly and the caller still gets the body's result — enumeration never breaks a run.
    store = wire(store=RecordingRunIndexStore(terminal_error=True))
    result = None
    async with _record("wx", 1, arguments={}) as run:
        run.observe("the body result")
        result = "the body result"
    # No exception escaped the CM; the terminal write was attempted (and swallowed).
    assert result == "the body result"
    assert len(store.terminals) == 1


async def test_terminal_write_failure_does_not_mask_a_body_error(wire):
    # When the body raises AND the terminal write also raises, the ORIGINAL body error
    # propagates unchanged — the swallowed store error must not replace it or pollute
    # its ``__context__`` (the secret-redaction invariants depend on a clean error).
    wire(store=RecordingRunIndexStore(terminal_error=True))
    with pytest.raises(ValueError, match="body boom") as exc_info:
        async with _record("wx", 1, arguments={}):
            raise ValueError("body boom")
    assert type(exc_info.value) is ValueError
    assert exc_info.value.__context__ is None


# -- the run's lineage through the kit opener ---------------------------------


async def test_direct_registration_opens_a_root_and_stores_its_trace_id(recording_monitoring, monkeypatch):
    # A direct (no-ambient) registration: the chokepoint OPENS a root span so the row
    # gets a trace + deep link, and stores the opened trace's id.
    store = RecordingRunIndexStore()
    install_run_index_store(monkeypatch, store)
    async with _record("wx", 1, arguments={}) as run:
        run.observe("ok")
    assert [s["name"] for s in recording_monitoring.writer.spans] == ["run"]
    assert recording_monitoring.writer.spans[0]["kind"] is SpanKind.CHAIN
    assert recording_monitoring.writer.spans[0]["trace_context"] is None
    assert store.starts[0]["trace_id"] == "trace-root"


async def test_direct_registration_deposits_the_ambient_carrier(recording_monitoring, monkeypatch):
    # The root-open ALSO deposits the ambient trace context through the generic carrier,
    # so a consumer the preset runs (an agent or composed tool) nests under this root instead of
    # minting a fresh, orphaned trace. Read the carrier from INSIDE the dispatch body.
    install_run_index_store(monkeypatch, RecordingRunIndexStore())
    seen = {}
    async with _record("wx", 1, arguments={}) as run:
        ctx = get_ambient_trace_context()
        seen["trace_id"] = ctx.trace_id if ctx is not None else None
        seen["parent_span_id"] = ctx.parent_span_id if ctx is not None else None
        run.observe("ok")
    assert seen["trace_id"] == "trace-root"
    assert seen["parent_span_id"] == recording_monitoring.writer.next_span_id
    # The carrier deposit is unwound once the dispatch ends — never leaked.
    assert get_ambient_trace_context() is None


async def test_ambient_root_present_nests_without_opening_a_second_root(recording_monitoring, monkeypatch):
    # A live span with no deposit (a hook's span): the chokepoint opens one ``run`` span as
    # its child, no second root, and stamps the row with the live trace id.
    writer = recording_monitoring.writer
    writer.active_trace_id = "trace-ambient"
    store = RecordingRunIndexStore()
    install_run_index_store(monkeypatch, store)
    with writer.start_span(name="caller", kind=SpanKind.TOOL):
        async with _record("wx", 1, arguments={}) as run:
            run.observe("ok")
    assert [(s["name"], s["trace_context"]) for s in writer.spans] == [("caller", None), ("run", None)]
    assert store.starts[0]["trace_id"] == "trace-ambient"


async def test_an_ambient_deposit_with_no_live_span_is_kept_and_opens_no_span(recording_monitoring, monkeypatch):
    store = RecordingRunIndexStore()
    install_run_index_store(monkeypatch, store)
    lineage = TraceContext(trace_id="a" * 32, parent_span_id=_PARENT)
    seen = {}
    with ambient_trace_context(lineage):
        async with _record("wx", 1, arguments={}) as run:
            seen["ambient"] = get_ambient_trace_context()
            run.observe("ok")
    assert recording_monitoring.writer.spans == []
    assert seen["ambient"] == lineage
    assert store.starts[0]["trace_id"] == "a" * 32


async def test_a_dispatch_that_raises_leaves_the_run_span_at_error(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore())
    with pytest.raises(ValueError, match="body boom"):
        async with _record("wx", 1, arguments={}):
            raise ValueError("body boom")
    (span,) = recording_monitoring.writer.spans
    assert [(u["level"], u["status_message"]) for u in span["span"].updates] == [(MonitoringLevel.ERROR, "body boom")]
    assert span["span"].ended


async def test_a_cancelled_dispatch_records_no_level_on_the_run_span(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore())
    with pytest.raises(asyncio.CancelledError):
        async with _record("wx", 1, arguments={}):
            raise asyncio.CancelledError
    (span,) = recording_monitoring.writer.spans
    assert span["span"].updates == []
    assert span["span"].ended


async def test_noop_backend_leaves_trace_id_null(monkeypatch):
    # No recording backend (the noop default): the root-open yields no trace id, so the
    # row's trace_id is legitimately NULL — the completeness gate excludes this case.
    reset_monitoring()
    store = RecordingRunIndexStore()
    install_run_index_store(monkeypatch, store)
    async with _record("wx", 1, arguments={}) as run:
        run.observe("ok")
    assert store.starts[0]["trace_id"] is None


async def test_terminal_write_carries_the_collected_resumed_interactions(wire):
    # A visit under the run's span notes each id it resumed/took through the ambient
    # collector armed by the record; the terminal write persists that list on the row.
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        chokepoint.note_resumed_interaction("i-a")
        chokepoint.note_resumed_interaction("i-b")
        run.observe("ok")
    assert store.terminals[0]["resumed_interactions"] == ["i-a", "i-b"]


async def test_a_resumed_question_is_noted_on_every_record_open_around_it():
    with chokepoint.collect_resumed_interactions() as outer:
        chokepoint.note_resumed_interaction("i-before")
        with chokepoint.collect_resumed_interactions() as inner:
            chokepoint.note_resumed_interaction("i-both")
        chokepoint.note_resumed_interaction("i-after")
    assert inner == ["i-both"]
    assert outer == ["i-before", "i-both", "i-after"]


async def test_nested_visit_ids_roll_up_to_the_outermost_row(wire):
    # A nested sub-preset dispatch opens NO row of its own (only the outermost calls the
    # chokepoint), so a note taken during it appends to the outermost run's collector.
    store = wire(store=RecordingRunIndexStore())
    async with _record("outer", 1, arguments={}) as run:
        chokepoint.note_resumed_interaction("i-outer")

        async def _nested_dispatch() -> None:
            # The nested preset body runs a visit that resumes an entry — it opens no
            # record, so its note rolls up to the outermost collector still armed here.
            chokepoint.note_resumed_interaction("i-nested")

        await _nested_dispatch()
        run.observe("ok")
    assert store.terminals[0]["resumed_interactions"] == ["i-outer", "i-nested"]


async def test_the_terminal_write_sums_the_usage_reported_under_the_run_each_figure_from_its_reports(wire):
    # A report from a task the dispatch spawned lands in the same collector; a figure no
    # report gives stays ``None``, and the cost is the sum of the reports that carry one.
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        report_dispatch_usage(TokenUsage(input_tokens=3, output_tokens=1, total_tokens=4))

        async def _spawned() -> None:
            report_dispatch_usage(TokenUsage(input_tokens=5, cost_usd=0.5))

        await asyncio.create_task(_spawned())
        run.observe("ok")
    assert store.terminals[0]["usage"] == TokenUsage(input_tokens=8, output_tokens=1, total_tokens=4, cost_usd=0.5)


async def test_a_run_that_reports_no_usage_writes_none_of_its_figures(wire):
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        run.observe("ok")
    assert store.terminals[0]["usage"] == TokenUsage()


def test_a_cost_sum_past_a_float_s_range_is_logged_and_left_out_and_the_tokens_still_summed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    report = TokenUsage(input_tokens=2, output_tokens=1, cost_usd=1e308)
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.runs"):
        usage = summed_usage([report, report])
    assert usage == TokenUsage(input_tokens=4, output_tokens=2)
    [record] = caplog.records
    assert record.getMessage() == "the cost of 2 usage reports overflows; it is left out of their usage"


async def test_a_run_that_resumes_nothing_records_an_empty_list(wire):
    store = wire(store=RecordingRunIndexStore())
    async with _record("wx", 1, arguments={}) as run:
        run.observe("ok")
    assert store.terminals[0]["resumed_interactions"] == []


async def test_note_outside_any_record_is_a_no_op_never_raises():
    # No collector armed (a door driving a visit with no run record open): the note
    # records nothing and raises nothing — the designed no-record case.
    chokepoint.note_resumed_interaction("i-orphan")


# -- the run's input and output on its root ----------------------------------


def _outputs(span: dict) -> list:
    return [u["output"] for u in span["span"].updates if u["output"] is not None]


async def test_the_run_root_records_the_arguments_and_the_result(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore())
    async with _record("wx", 1, arguments={"city": "x"}) as run:
        run.observe({"temp": 3})
    (span,) = recording_monitoring.writer.spans
    assert span["input"] == {"city": "x"}
    assert _outputs(span) == [{"temp": 3}]


async def test_an_in_process_park_records_the_park_as_the_output(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore())
    parked = SuspendedInteraction(interaction_id="i1", expiry_at=None)
    async with _record("wx", 1, arguments={"q": 1}) as run:
        run.observe(parked)
    (span,) = recording_monitoring.writer.spans
    assert _outputs(span) == [parked]


async def test_a_dispatch_that_raises_after_observing_records_no_output(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore())

    async def _observe_then_raise() -> None:
        async with _record("wx", 1, arguments={"q": 1}) as run:
            run.observe("ok")
            raise ValueError("late")

    with pytest.raises(ValueError, match="late"):
        await _observe_then_raise()
    (span,) = recording_monitoring.writer.spans
    assert span["input"] == {"q": 1}
    assert _outputs(span) == []
    assert [u["level"] for u in span["span"].updates] == [MonitoringLevel.ERROR]


async def test_a_run_left_unrecorded_by_a_failed_start_still_records_its_output(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore(start_error=True))
    async with _record("wx", 1, arguments={"q": 1}) as run:
        run.observe("ok")
    (span,) = recording_monitoring.writer.spans
    assert _outputs(span) == ["ok"]


async def test_an_in_process_result_keeps_its_secret_wrapper_for_the_writer_to_mask(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore())
    wrapped = {"token": SecretValue("s3cr3t")}
    async with _record("wx", 1, arguments={"q": 1}) as run:
        run.observe(wrapped)
    (span,) = recording_monitoring.writer.spans
    assert _outputs(span) == [wrapped]


async def test_a_kept_deposit_records_no_input_or_output(recording_monitoring, monkeypatch):
    install_run_index_store(monkeypatch, RecordingRunIndexStore())
    with ambient_trace_context(TraceContext(trace_id="a" * 32, parent_span_id=_PARENT)):
        async with _record("wx", 1, arguments={"q": 1}) as run:
            run.observe("ok")
    assert recording_monitoring.writer.spans == []
