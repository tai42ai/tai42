"""Runs that wait for one another on one neutral driver, each parked, told and ended through the kit, for a test that
answers a question one of them asked through the platform's drive."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

from tai42_contract.interactions import (
    CHAINED_PARK_TOKEN_KEY,
    ChainedResume,
    ResumeBuffered,
    RunDoor,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import DeliveryAddress
from tai42_kit.interactions.park_index import ReplacedStep, Waiter
from tai42_kit.interactions.park_wait import buffer_answer, deliver_end

from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import waiter_doors

from ._continuation_support import seed_due
from ._neutral_driver import NeutralDriver

ABOUT = SubjectCandidates(target_kind="tool", target_name="waiting", by_kind={"person": "p-1"})

#: The turn of the receiver that answers.
RECEIVERS_TURN = "turn-now"


class Asks(str):
    """A run's next act: it asks the question of this id."""

    __slots__ = ()


def routing_of(run: str) -> ChainedResume:
    """The routing of the call ``run`` waits for; its chain key is the name of the run's step."""
    return ChainedResume(f"{run}_deliver", run, (run,))


def door_of(run: str, **over: Any) -> RunDoor:
    """The door ``run`` was started at: an address of its own, and a turn of its own that holds its writes."""
    door = RunDoor(
        run_delivery_id=f"rd-{run}",
        delivery=DeliveryAddress(tool=f"{run}_address", context=None),
        deferred_binding=None,
        identity="waiting-key",
        fingerprint="fp-w",
        state_context=StateContext(
            door="api:tools", candidates=ABOUT, thread=None, actor="alice", turn_id=f"turn-{run}"
        ),
        caller_ask_landing=None,
        record_frames=(),
        follow_up=None,
    )
    return door.model_copy(update=over)


class WaitingRuns:
    """The app's tools over the runs of ``driver``: each run ends with, or asks, what ``acts`` holds next for it.

    ``fired`` is what each address was sent, in order: the address, the status and the end. ``answered`` runs once the
    drive of an answer has its return, before the platform reads it.
    """

    def __init__(self, driver: NeutralDriver) -> None:
        self.driver = driver
        self.acts: dict[str, deque[Any]] = defaultdict(deque)
        self.fired: list[tuple[str, str, Any]] = []
        self.answered: Callable[[], Awaitable[None]] | None = None

    async def wait(self, run: str, *, on: ChainedResume | None = None, door: RunDoor | None = None) -> None:
        """Park ``run``, started at ``door``, on the call it made; ``on`` is the routing of the run it is nested in."""
        await waiter_doors.record_waiter(run, door or door_of(run), until=None)
        await self.driver.park(run, waiter=None if on is None else Waiter(on, f"rd-{on.chain_key}"))

    async def run_tool(self, key: str, arguments: dict[str, Any], **_named: Any) -> Any:
        if key == "resume_tool":
            returned = await self._go_on(arguments["interaction_id"], arguments["ask_result"])
            if self.answered is not None:
                await self.answered()
            return returned
        if key.endswith("_deliver"):
            return await self._go_on(arguments[CHAINED_PARK_TOKEN_KEY], arguments["result"])
        self.fired.append((key, arguments["status"], arguments["result"]))
        return None

    async def _go_on(self, member: str, told: Any) -> Any:
        """Drive the run parked on ``member`` with what it is told; an ended one delivers its recorded end again."""
        index = self.driver.index
        entry = await index.read_entry(member)
        assert entry is not None, member
        if index.tombstone_kind(entry) == "resolved":
            record = await index.read_tombstone_resolution(entry)
            assert record is not None
            return self._raised(await deliver_end(index, record))
        thread, step = index.entry_coordinates(entry)
        progress = await buffer_answer(index, thread, step, member, told)
        if progress.remaining:
            return ResumeBuffered(remaining_ids=progress.remaining)
        act = self.acts[thread].popleft()
        async with index.claim(thread, step) as lease:
            barrier = await index.read_barrier(thread, step)
            assert barrier is not None
            if isinstance(act, Asks):
                question = str(act)
                wait = SuspendedInteraction(interaction_id=question, interaction_ids=[question])
                await index.persist(
                    thread_id=thread,
                    step=question,
                    entries={question: {"run": thread}},
                    expected={question: None},
                    deadlines={question: None},
                    entry_ttl={question: 1000},
                    barrier_ttl=2000,
                    replaces=ReplacedStep(lease, list(barrier.expected), wait),
                )
                return wait
            record = await index.finalize(
                lease,
                member_ids=list(barrier.expected),
                resolution="terminal",
                value=act,
                fields_read=barrier.fields_read(),
            )
        return self._raised(await deliver_end(index, record))

    @staticmethod
    def _raised(end: Any) -> Any:
        """``end`` as a tool gives it: a failed one raised."""
        if isinstance(end, RunFailed):
            raise RunTerminalFailed(end.outcome, reply=end.reply, run_delivery_id=end.run_delivery_id)
        return end


async def answer(
    wired: SimpleNamespace, question: str, *, received: bool = True, turn: str = "rd-receiver", **over: Any
) -> Any:
    """The platform's drive of the answer to ``question``, stored under the run ``turn``; what a receiver reads of it.

    With ``received`` false nobody waits for it, as at a redelivery.
    """
    if received:
        await seed_due(wired.store, wired.fake, question)
    asked = StateContext(door="api:tools", candidates=ABOUT, thread=None, actor="alice", turn_id="turn-asked")
    given: dict[str, Any] = {
        "park_context": asked,
        "resumer_context": asked.model_copy(update={"turn_id": RECEIVERS_TURN}) if received else None,
        "deferred_binding": None,
        "output_stages": None,
        **over,
    }
    return await continuation_module.drive_and_deliver(
        wired.store,
        identity="svc-key",
        fingerprint="fp-1",
        tool="resume_tool",
        interaction_id=question,
        answer="go",
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        park_asked_by=("main",),
        delivery=DeliveryAddress(tool="asked_address", context=None),
        run_delivery_id=turn,
        candidates=None,
        receives_outcome=received,
        **given,
    )


__all__ = ["ABOUT", "RECEIVERS_TURN", "Asks", "WaitingRuns", "answer", "door_of", "routing_of"]
