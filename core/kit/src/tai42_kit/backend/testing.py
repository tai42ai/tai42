"""Stand-ins for the app facets a backend's worker drives, and for the schedule store its fire reads.

A backend plugin's tests bind an app built from these: the lifecycle whose readiness latch the
worker gate awaits, the tools facet that records each worker run, the interactions facet the fire
binds and visits through, the resource manager that renders a templated text, and the monitoring
facet whose writer a forked worker child flushes and shuts down. ``host_loop_on_thread`` is the
loop a host hands a worker, run on a thread of its own, and ``sleep_then`` a job that sleeps, then
returns a value.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import Any, cast

from tai42_contract.backend import StoredSchedule
from tai42_contract.backend.schedule_store import ScheduleStore
from tai42_contract.interactions import (
    RunEndRecord,
    ToolHandOver,
    VisitOutcome,
    deferred_binding_scope,
    follow_up_scope,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PresetParkStages
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import HandedInput, RecordInputFire
from tai42_contract.states import StateContext
from tai42_contract.template import TemplatedText, TemplateNotFoundError

from tai42_kit.backend import stored_schedules
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.plugins.testing import RecordingLifecycle, RecordingTools
from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.run_bound import run_bound
from tai42_kit.utils.state_context import current_state_context, state_context

__all__ = [
    "CountingMonitoring",
    "RecordingFireInteractions",
    "RecordingFireStore",
    "RecordingWorkerTools",
    "StoredTemplates",
    "WorkerLifecycle",
    "host_loop_on_thread",
    "schedule_store_on",
    "sleep_then",
]

_LOOP_THREAD_STOP_SECONDS = 5.0


class WorkerLifecycle(RecordingLifecycle):
    """The ``lifecycle`` facet a worker gate awaits, recording every hook it is given.

    ``ready`` is set, so ``wait_until_ready`` resolves at once unless a test clears it.
    ``waiting_on_fleet`` is set inside a ``waiting_on_fleet_work`` span and ``fleet_waits`` counts
    the spans. ``admitted_job`` admits nothing: no serving generation counts the worker's jobs.
    """

    def __init__(self) -> None:
        """Start ready, outside any fleet-work span."""
        super().__init__()
        self.ready = asyncio.Event()
        self.ready.set()
        self.fleet_waits = 0
        self.waiting_on_fleet = False

    async def wait_until_ready(self) -> None:
        """Wait for ``ready``."""
        await self.ready.wait()

    @asynccontextmanager
    async def waiting_on_fleet_work(self) -> AsyncIterator[None]:
        """Count the span and hold ``waiting_on_fleet`` set inside it."""
        self.fleet_waits += 1
        self.waiting_on_fleet = True
        try:
            yield
        finally:
            self.waiting_on_fleet = False

    @contextmanager
    def admitted_job(self) -> Iterator[None]:
        """Admit nothing."""
        yield


class RecordingWorkerTools(RecordingTools):
    """The ``tools`` facet a worker runs its jobs through.

    Each run is recorded in ``run_calls`` with what the run saw: whether it ran detached, whether
    under a run bound, whether its sync tool was offloaded and its retry level. A run answers through ``reply``,
    which by default raises ``run_error`` when it is set and returns ``run_result`` otherwise.
    """

    def __init__(self) -> None:
        """Start with no tool registered and no run made."""
        super().__init__()
        self.run_calls: list[tuple[str, dict[str, Any]]] = []
        self.run_result: Any = None
        self.run_error: BaseException | None = None
        self.detached_seen: list[bool] = []
        self.bounded_seen: list[bool] = []
        self.offloads: list[bool] = []
        self.retries: list[RetryLevel] = []
        self.reply: Callable[[str, dict[str, Any]], Awaitable[Any]] = self._result_or_error

    async def _result_or_error(self, _key: str, _arguments: dict[str, Any]) -> Any:
        if self.run_error is not None:
            raise self.run_error
        return self.run_result

    async def run_tool(
        self,
        key: str,
        arguments: dict[str, Any],
        *,
        offload_sync: bool = False,
        extras: dict[str, Any] | None = None,  # noqa: ARG002 - the facet's argument; the recording answers alike with any
        raise_failed_result: bool = False,  # noqa: ARG002 - the facet's argument; the answer is what ``reply`` gives
        retry: RetryLevel = RetryLevel.NEVER_REACHED,
    ) -> Any:
        """Record the run and what it saw, then answer through ``reply``."""
        self.run_calls.append((key, arguments))
        self.detached_seen.append(in_detached_run())
        self.bounded_seen.append(run_bound() is not None)
        self.offloads.append(offload_sync)
        self.retries.append(retry)
        return await self.reply(key, arguments)


class RecordingFireInteractions:
    """The ``interactions`` facet a worker's fire binds and visits through.

    Each bind is recorded in ``binds`` as its door and stamped pair; a schedule fire's owner in
    ``fire_owners``. The continuation frame deposits the job's carried context under the
    ``continuation`` door. ``visit`` runs the start callable, so the tool runs under the deposited
    context, records the visit in ``visit_calls`` and reports its result; with ``park_sentinel``
    set it reports a caller-ask park holding the sentinel instead. A fire at a tool is recorded in
    ``tool_hand_overs`` and visits as the hand-over does. A fire at a session or an agent is
    recorded in ``handed_over`` with the state context it was handed over under, and answers its
    input as queued on the session the target names (``hand_over_failure`` set: raises it).
    ``record_frames`` are the records in force, set by a test at a submit and bound by a job for its
    run. ``waited_keys`` holds each key a wait for a person is noted under, and the seconds its note stands.
    A follow-up is claimed once per completion id, each claim's id in ``follow_ups_claimed``; a
    delivery is authorized for the id ``delivering`` alone. ``end_record`` is the end record of the
    run in force.
    """

    def __init__(self) -> None:
        """Start with nothing bound, visited or parked."""
        self.visit_calls: list[SimpleNamespace] = []
        self.binds: list[tuple[str, str | None, str | None]] = []
        self.fire_owners: list[str] = []
        self.parked_contexts: list[Any] = []
        self.fire_identity: tuple[str, str] | None = None
        self.park_sentinel: Any = None
        self.handed_over: list[tuple[RecordInputFire, Any]] = []
        self.tool_hand_overs: list[ToolHandOver] = []
        self.hand_over_failure: Exception | None = None
        self.record_frames: tuple[RecordFrame, ...] = ()
        self.waited_keys: dict[str, int] = {}
        self.follow_ups_claimed: list[str] = []
        self.delivering: str | None = None
        self.end_record = RunEndRecord(run_delivery_id="run-1", nested=False, stages=PresetParkStages())

    def current_fire_identity(self) -> tuple[str, str] | None:
        """The fire identity a test set."""
        return self.fire_identity

    def current_record_frames(self) -> tuple[RecordFrame, ...]:
        """The record frames in force."""
        return self.record_frames

    @contextmanager
    def record_frames_bound(self, frames: Sequence[RecordFrame]) -> Iterator[None]:
        """Put ``frames`` in force for the block; those before them after."""
        kept, self.record_frames = self.record_frames, tuple(frames)
        try:
            yield
        finally:
            self.record_frames = kept

    async def note_waited_under(self, key: str, *, for_seconds: int) -> None:
        """Hold ``key`` in ``waited_keys`` with ``for_seconds``."""
        self.waited_keys[key] = for_seconds

    async def waited_under(self, key: str) -> bool:
        """Whether ``waited_keys`` holds ``key``."""
        return key in self.waited_keys

    def run_record_frames(self) -> tuple[RecordFrame, ...]:
        """The record frames in force."""
        return self.record_frames

    def capture_run_end_record(self) -> RunEndRecord:
        """The end record in force."""
        return self.end_record

    @contextmanager
    def run_end_record_bound(self, record: RunEndRecord) -> Iterator[None]:
        """Put ``record`` in force for the block, the state binding and the follow-up around it withheld."""
        kept, self.end_record = self.end_record, record
        try:
            with deferred_binding_scope(None), follow_up_scope(None):
                yield
        finally:
            self.end_record = kept

    def assert_delivery_authorized(self, completion_id: str | None) -> None:
        """Raise unless ``completion_id`` is the one ``delivering`` names."""
        if completion_id is None or completion_id != self.delivering:
            raise PermissionError(f"delivery refused: {completion_id!r}")

    async def claim_follow_up(self, completion_id: str) -> bool:
        """Claim the follow-up of ``completion_id``: true for the first claim alone."""
        if completion_id in self.follow_ups_claimed:
            return False
        self.follow_ups_claimed.append(completion_id)
        return True

    async def list_parked_for(self, context: Any) -> list[Any]:
        """Record the context asked for; nothing is parked."""
        self.parked_contexts.append(context)
        return []

    async def hand_over_record_input(self, fire: RecordInputFire) -> HandedInput:
        """Record ``fire`` and the state context it is handed over under; its input queued on the target's session."""
        if self.hand_over_failure is not None:
            raise self.hand_over_failure
        self.handed_over.append((fire, current_state_context()))
        return HandedInput(session_id=fire.target_name, input_id=fire.input_id, turn=None)

    async def hand_over_to_tool(self, fire: ToolHandOver) -> VisitOutcome:
        """Record ``fire``, then visit as the hand-over does, with what it was given."""
        self.tool_hand_overs.append(fire)
        return await self.visit(
            target_name=fire.target_name,
            cancel=fire.cancel,
            resume=fire.resume,
            start=fire.start,
            extras=dict(fire.extras),
            state_binding=fire.state_binding,
            binding_owner=fire.binding_owner,
            receives_outcome=fire.receives_outcome,
        )

    async def visit(
        self,
        *,
        target_name: str,
        cancel: list[str],
        resume: list[Any],
        start: Any,
        extras: dict[str, Any],
        state_binding: Any,
        binding_owner: Any = None,
        receives_outcome: bool,
    ) -> VisitOutcome:
        """Run ``start`` and record the visit with the state context it ran under."""
        result = await start(extras) if start is not None else None
        self.visit_calls.append(
            SimpleNamespace(
                target_name=target_name,
                cancel=list(cancel),
                resume=list(resume),
                started=start is not None,
                extras=dict(extras),
                state_binding=state_binding,
                binding_owner=binding_owner,
                receives_outcome=receives_outcome,
                context=current_state_context(),
            )
        )
        if self.park_sentinel is not None:
            return VisitOutcome(action="started", kind="asks", suspended=self.park_sentinel)
        return VisitOutcome(
            action="started" if start is not None else "none",
            kind="result" if start is not None else "none",
            result=result,
        )

    def bound_execution_identity_for_fire(
        self, runs_as: str | None, fingerprint: str | None, *, owner: str
    ) -> AbstractAsyncContextManager[None]:
        """Record a schedule bind and its owner; the bind holds nothing."""
        self.binds.append(("schedule", runs_as, fingerprint))
        self.fire_owners.append(owner)
        return _holding_nothing()

    @asynccontextmanager
    async def continuation_job_frame(
        self, runs_as: str | None, fingerprint: str | None, context: StateContext | None
    ) -> AsyncIterator[None]:
        """Record a continuation bind and deposit ``context`` under the ``continuation`` door."""
        self.binds.append(("continuation", runs_as, fingerprint))
        if context is None:
            yield
            return
        with state_context(context.model_copy(update={"door": "continuation"})):
            yield


@asynccontextmanager
async def _holding_nothing() -> AsyncIterator[None]:
    yield


class StoredTemplates:
    """The resource manager's templated-text render over the stored templates in ``templates``.

    Inline ``content`` renders to itself and a stored ``id`` to its template; a missing id, or a
    text with neither, raises.
    """

    def __init__(self) -> None:
        """Start with no template stored."""
        self.templates: dict[str, str] = {}

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:  # noqa: ARG002 - the facet's argument; the recorded templates have one language
        """Render ``text`` from its inline content or its stored template."""
        if text.content is not None:
            return text.content
        if text.id is None:
            raise ValueError("a templated text sets exactly one of 'content' or 'id'; neither was supplied")
        if text.id not in self.templates:
            raise TemplateNotFoundError(f"references stored id {text.id!r}, which could not be fetched: not stored")
        return self.templates[text.id]


class RecordingFireStore:
    """The schedule store a fire reads its row from and writes its outcome to.

    A read answers with ``schedule`` under the name asked; each outcome written is recorded in
    ``fire_errors`` as the schedule's name and the error, ``None`` for a fire that worked.
    """

    def __init__(self, schedule: StoredSchedule) -> None:
        """Answer every read with ``schedule``."""
        self.schedule = schedule
        self.fire_errors: list[tuple[str, Any]] = []

    async def read(self, name: str) -> StoredSchedule:
        """The held row, under ``name``."""
        return self.schedule.model_copy(update={"name": name})

    async def set_fire_outcome(self, name: str, outcome: Any, *, read: Any) -> bool:  # noqa: ARG002 - the store's argument; the one row has no error newer than it
        """Record the outcome written; the row is always there, with no error written since ``read``."""
        self.fire_errors.append((name, outcome))
        return True


@contextmanager
def schedule_store_on(
    store: ScheduleStore | RecordingFireStore, settings: Callable[[], BackendDispatchSettings]
) -> Iterator[None]:
    """Run the block on ``store`` as the committed schedule store; on exit the registrations of entry are back.

    ``settings`` is the backend's settings accessor the reads of the stored schedules take. A
    :class:`RecordingFireStore` holds the two calls a fire makes on the store, so it stands in for the whole
    store at a fire.
    """
    with stored_schedules.registrations_fresh():
        stored_schedules.register_schedule_store(cast("ScheduleStore", store), settings)
        yield


class _CountingWriter:
    def __init__(self) -> None:
        self.shutdown_calls = 0
        self.flush_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    def flush(self) -> None:
        self.flush_calls += 1


class CountingMonitoring:
    """The ``monitoring`` facet whose active backend's writer counts its ``flush`` and ``shutdown`` calls.

    The counts are ``active.writer.flush_calls`` and ``active.writer.shutdown_calls``.
    """

    def __init__(self) -> None:
        """Start with nothing flushed or shut down."""
        self.active = SimpleNamespace(writer=_CountingWriter())


@contextmanager
def host_loop_on_thread() -> Iterator[asyncio.AbstractEventLoop]:
    """A new event loop run forever on a daemon thread of its own, stopped and closed on exit."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="host loop", daemon=True)
    thread.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(_LOOP_THREAD_STOP_SECONDS)
        loop.close()


async def sleep_then(seconds: float, value: object = None) -> object:
    """Sleep ``seconds`` on the running loop, then return ``value``."""
    await asyncio.sleep(seconds)
    return value
