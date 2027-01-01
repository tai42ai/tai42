"""The tool bridge: an engine's call of a platform tool, run through ``run_tool`` as a nested call of its turn's run.

The call runs under the acting turn's bind — its door, its bound identity — its thread the session;
``list``, ``describe`` and ``search`` read the bind's tool reach, and a call of a tool outside it is refused;
``bridge.call`` and ``bridge.result`` record it in the log, its entry on the turn's row ``calls``
holds its attempts, cost and connection, after the entries of the calls its tool made. A call's end — its
``bridge.result``, its entry and those — is one write of the
holder, committed whole or not at all, so a holder's take-over finds a call answered or unanswered, never half
written. A call is its task's from its presentation to its end: a presented ``call_id`` is joined where its task still
runs, else registered with a new task before anything is awaited; the task reads the log before it writes anything and
answers an id the log already holds from it, so an id is run once; else it writes its ``bridge.call``, runs its
dispatch and writes its end — its own result, or ``stopped`` where its turn's stop ended it — and the kind's awaiting
``call`` returns what the task returns, once that end is written. Arguments or a result Postgres refuses are left out of
the record: the tool and the kind get the real ones, and an id whose result was left out is answered as failed. The
caller's own cancel ends its wait and nothing of the call. Only ``end_call`` and a second cancel of the hold's end
cancel a call's task: the hold's end waits for the tasks through its first cancel, so there a call's end once begun is
written and answered to its caller. A call whose hold ends while it runs ends with it, its dispatch cancelled and
nothing written, the next holder's take-over writing its end; a call whose end the hold could not write is answered as
that take-over writes it.

A turn's own work runs among the calls too (``run_among_calls``): the turn's stop and the hold's end end it as they end
a call, and it writes no event and no entry.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from pydantic_core import to_jsonable_python
from tai42_contract.agent_kinds import BridgeCallResult, BridgeTool, BridgeToolDefinition
from tai42_contract.app import tai42_app
from tai42_contract.monitoring import TokenUsage
from tai42_contract.sessions import AGENT_TEMPLATE_KIND
from tai42_contract.states import StateContext
from tai42_contract.tools import collect_dispatch_usage
from tai42_kit.utils.error_text import error_text, failure_text
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.interactions.asker_context import SessionAsker, session_asker
from tai42_skeleton.runs.chokepoint import summed_usage
from tai42_skeleton.runs.connections_used import CallConnection, noting_call_connection, noting_connections
from tai42_skeleton.runs.nested_calls import collecting_nested_calls, nested_call_entry, recorded_digest
from tai42_skeleton.runs.recorded_values import recordable, row_value
from tai42_skeleton.sessions.act_refusals import ActRefusedError, LeftToNextHolderError
from tai42_skeleton.sessions.actor.held import TurnBind
from tai42_skeleton.sessions.actor.kind_events import refuse_unrecordable
from tai42_skeleton.tools.dispatch_scope import collecting_call_attempts
from tai42_skeleton.tools.door_run import nested_in_open_run
from tai42_skeleton.tools.reach_search import rank_reach, tool_line
from tai42_skeleton.tools.stage_frames import record_frame

logger = logging.getLogger(__name__)

#: The id a turn's conversion of its files has among the hold's calls. No engine's call has it: the bridge refuses an
#: id the log cannot hold, as one with a NUL.
CONVERSION_CALL: Final = "\x00conversion"

#: Writes one bridge event of the acting turn: ``(event, data)``.
BridgeEventWriter = Callable[[str, dict[str, Any]], Awaitable[None]]

#: Writes a call's end in one write: its ``bridge.result`` data and its entries on the turn's row ``calls``.
BridgeEndWriter = Callable[[dict[str, Any], list[dict[str, Any]]], Awaitable[None]]

#: How a call ended before its dispatch's own end: by its turn's stop, or by its hold's end.
CallEnd = Literal["stopped", "lost"]

#: Where a call's task is: before its dispatch, in it, or writing the call's end.
CallStage = Literal["before dispatch", "dispatching", "ending"]


def _out_of_reach(tool: str) -> str:
    """The refusal of an act of the bridge naming ``tool``, which the session's reach does not hold."""
    return f"tool {tool} is not in the session's reach"


@dataclass(frozen=True, slots=True)
class BridgeCallMade:
    """A bridge call: its id, its tool and its recorded arguments' digest, ``None`` where they have none on record."""

    call_id: str
    name: str
    arguments_digest: str | None


@dataclass
class InFlightCall:
    """A call, or a turn's own work, whose task runs: ``turn`` the turn whose stop ends it, ``None`` for an open work's.

    ``ended_with`` is the end its turn's stop or its hold's end set while the call had no result of its own yet, and
    ``stage`` where its task is.
    """

    turn: int | None
    task: asyncio.Task[Any] = field(init=False)
    ended_with: CallEnd | None = None
    stage: CallStage = "before dispatch"


def _never() -> bool:
    return False


@dataclass
class ActingTurn:
    """The turn a bridge call acts for: its session, number and row, and its bind read when an act needs it.

    ``in_flight`` holds every call of the hold from its presentation to its task's end, and the turn's conversion of its
    files while it runs; ``child_ended`` is the hold's
    door for the end of each call's task; ``stopped`` reads whether the turn's stop has run. ``template`` is the name
    of the session's template, the record every act of the turn runs under.
    """

    session_id: str
    number: int
    run_id: str
    template: str
    bind: Callable[[], Awaitable[TurnBind]]
    child_ended: Callable[[asyncio.Task[Any]], None]
    in_flight: dict[str, InFlightCall] = field(default_factory=dict)
    stopped: Callable[[], bool] = _never


def stopped_result(call_id: str) -> BridgeCallResult:
    """The result of a call its turn's stop ended."""
    return BridgeCallResult(ok=False, error=f"call {call_id} was stopped")


def lost_result(call_id: str) -> BridgeCallResult:
    """The result of a call whose holder was lost before its end."""
    return BridgeCallResult(ok=False, error=f"call {call_id} was lost with its worker")


def unstored_result(call_id: str) -> BridgeCallResult:
    """The result, read from the log, of a call that ran and whose result the log left out."""
    return BridgeCallResult(ok=False, error=f"call {call_id} ran, and its result could not be stored")


def _stored(made: BridgeCallMade, part: str, value: Any) -> dict[str, Any]:
    """``part`` of the record of ``made``; left out, and logged, where Postgres refuses ``value``."""
    return recordable(f"call {made.call_id!r} of {made.name!r}", part, row_value, value)


def end_call(call: InFlightCall, end: CallEnd) -> None:
    """End ``call`` with ``end`` where it is not writing its own end yet.

    A dispatch running is cancelled, one not begun never begins. A call writing its own end is not ended again.
    """
    if call.stage == "ending":
        return
    call.ended_with = end
    if call.stage == "dispatching":
        call.task.cancel()


def end_calls_with_the_hold(in_flight: dict[str, InFlightCall]) -> list[asyncio.Task[Any]]:
    """End every call of an ended hold, its end left to the next holder: their tasks, to await."""
    for call in in_flight.values():
        end_call(call, "lost")
    return [call.task for call in in_flight.values()]


def end_calls_of_turn(in_flight: dict[str, InFlightCall], turn: int) -> list[asyncio.Task[Any]]:
    """End every call of the stopped turn ``turn`` ``stopped``: their tasks, to await. An open work's call runs on."""
    calls = [call for call in in_flight.values() if call.turn == turn]
    for call in calls:
        end_call(call, "stopped")
    return [call.task for call in calls]


async def _until_ended[T](call: InFlightCall, dispatch: Callable[[], Awaitable[T]]) -> T | None:
    """What ``dispatch`` gives, run in ``call``'s task; ``None`` where an end came before it began or while it ran."""
    if call.ended_with is not None:
        return None
    call.stage = "dispatching"
    try:
        result = await dispatch()
    except asyncio.CancelledError:
        if call.ended_with is None:
            raise
        # The end's own cancel, taken back: what follows the end is still this task's.
        call.task.uncancel()
        return None
    return None if call.ended_with is not None else result


async def run_among_calls[T](
    in_flight: dict[str, InFlightCall], call_id: str, turn: int, work: Callable[[], Awaitable[T]]
) -> T | None:
    """Run ``work`` of turn ``turn`` in a task of its own among the calls ``in_flight``; what it gives.

    ``None`` where the turn's stop or the hold's end ended it: the task takes that as its end and raises nothing, a
    failure met while it ends logged. Any other failure is raised here, to the turn, and never ends the hold. The
    caller's own cancel ends its wait and nothing of the work.
    """
    call = InFlightCall(turn=turn)

    async def run() -> T | None:
        try:
            return await _until_ended(call, work)
        except Exception:
            if call.ended_with is None:
                raise
            logger.warning("sessions: a work of turn %s failed while it was ended", turn, exc_info=True)
            return None
        finally:
            del in_flight[call_id]

    call.task = asyncio.create_task(run())
    in_flight[call_id] = call
    return await asyncio.shield(call.task)


async def end_bridge_call(
    write_end: BridgeEndWriter,
    made: BridgeCallMade,
    result: BridgeCallResult,
    *,
    attempts: list[dict[str, Any]] | None = None,
    connection: dict[str, Any] | None = None,
    nested: list[dict[str, Any]] | None = None,
) -> None:
    """End a call: its ``bridge.result`` in the log and its entry on the ``calls`` of its turn's row, in one write.

    ``nested`` is the entries of the calls its tool made, written before its own. A figure the call never reported is
    the entry's absent value: no attempts, no cost, no connection. A result Postgres refuses is left out of both; an
    error and the tool's name are written in both as a failure's text is stored.
    """
    name = failure_text(made.name)
    error = None if result.error is None else failure_text(result.error)
    outcome = {"ok": True, **_stored(made, "result", result.result)} if result.ok else {"ok": False, "error": error}
    data: dict[str, Any] = {"call_id": made.call_id, "name": name, **outcome}
    if result.cost_usd is not None:
        data["cost_usd"] = result.cost_usd
    entry = nested_call_entry(
        call_id=made.call_id,
        name=name,
        arguments_digest=made.arguments_digest,
        outcome=outcome,
        attempts=attempts if attempts is not None else [],
        cost_usd=result.cost_usd,
        connection=connection,
    )
    await write_end(data, [*(nested if nested is not None else []), entry])


@dataclass
class _Collected:
    """What a call's dispatch collected as it ran.

    Its attempts, the connection it used, its model calls' usage and the entries of the calls its tool made.
    """

    attempts: list[dict[str, Any]] = field(default_factory=list)
    connection: CallConnection = field(default_factory=CallConnection)
    usage: list[TokenUsage] = field(default_factory=list)
    nested: list[dict[str, Any]] = field(default_factory=list)

    def costed(self, result: BridgeCallResult) -> BridgeCallResult:
        """``result`` with the cost of the usage collected; none where no usage was reported."""
        return result.model_copy(update={"cost_usd": summed_usage(self.usage).cost_usd})


class SessionBridge:
    """The bridge of one acting turn, or of one open work under the turn that started it."""

    def __init__(
        self,
        acting: ActingTurn,
        *,
        logged_result: Callable[[str], Awaitable[BridgeCallResult | None]],
        write_event: BridgeEventWriter,
        write_end: BridgeEndWriter,
        asker: Callable[[str], SessionAsker],
        work_id: str | None = None,
    ) -> None:
        """Bind the bridge to its acting turn, the log's read and its writers of a call's events and of its end.

        ``asker`` gives the asker each call's acts ask through, by its ``call_id``.
        """
        self._acting = acting
        self._logged_result = logged_result
        self._write = write_event
        self._write_end = write_end
        self._asker = asker
        self._work_id = work_id

    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        """Run ``tool`` once for the engine's call ``call_id``.

        A call in flight is joined; the task answers one the log already holds from the log. A ``call_id`` the log
        cannot hold is refused, the tool not run.
        """
        refuse_unrecordable("the call's id", call_id)
        call = self._acting.in_flight.get(call_id)
        if call is None:
            call = self._presented(call_id, tool, arguments)
        try:
            return await asyncio.shield(call.task)
        except LeftToNextHolderError:
            # The hold could not write the call's record: a refused ``bridge.call`` leaves nothing in the log and the
            # kind runs the call at its next holder; a refused end is written ``lost`` by the next holder's take-over.
            return lost_result(call_id)

    def _presented(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> InFlightCall:
        """Register the call and start its task; one presented on a stopped turn ends ``stopped`` undispatched."""
        stopped = self._acting.stopped()
        call = InFlightCall(turn=None if self._work_id is not None else self._acting.number)
        call.task = asyncio.create_task(self._run(call, call_id, tool, dict(arguments)))
        call.task.add_done_callback(self._acting.child_ended)
        self._acting.in_flight[call_id] = call
        if stopped:
            end_call(call, "stopped")
        return call

    async def _run(self, call: InFlightCall, call_id: str, tool: str, arguments: dict[str, Any]) -> BridgeCallResult:
        """The call's record: its ``bridge.call``, its dispatch unless an end came first, then its end.

        The log is read first: an id it already answers is answered from it and nothing is written. The log and the
        entry's digest take the arguments as recorded, the dispatch takes them as given. The end — its
        result and its entry — holds what the dispatch collected, a stopped dispatch's up to its stop. The end of a
        call its hold's end ended is not written here: it is the next holder's.
        """
        collected = _Collected()
        try:
            logged = await self._logged_result(call_id)
            if logged is not None:
                return logged
            recorded = await instance.app._tool_binding.recorded_arguments(tool, arguments)
            made = BridgeCallMade(call_id=call_id, name=tool, arguments_digest=recorded_digest(tool, recorded))
            if call.ended_with != "lost":
                data = {"call_id": made.call_id, "name": failure_text(made.name)}
                await self._write("bridge.call", {**data, **_stored(made, "arguments", recorded)})
            result = await _until_ended(call, lambda: self._dispatch(made, arguments, collected))
            call.stage = "ending"
            if call.ended_with == "lost":
                return lost_result(call_id)
            result = collected.costed(result if result is not None else stopped_result(call_id))
            await end_bridge_call(
                self._write_end,
                made,
                result,
                attempts=collected.attempts,
                connection=collected.connection.record,
                nested=collected.nested,
            )
            return result
        finally:
            del self._acting.in_flight[call_id]

    async def _dispatch(
        self, made: BridgeCallMade, arguments: dict[str, Any], collected: _Collected
    ) -> BridgeCallResult:
        acting = self._acting
        tool = made.name
        try:
            bind = await acting.bind()
        except ActRefusedError as exc:
            return BridgeCallResult(ok=False, error=error_text(exc))
        if tool not in bind.reach:
            return BridgeCallResult(ok=False, error=_out_of_reach(tool))
        context = StateContext(door=bind.door, candidates=None, thread=acting.session_id, run=acting.run_id)
        try:
            with (
                execution_identity_scope(bind.identity),
                state_context(context),
                record_frame(AGENT_TEMPLATE_KIND, acting.template),
                session_asker(self._asker(made.call_id)),
                nested_in_open_run(),
                collecting_call_attempts() as collected.attempts,
                collect_dispatch_usage() as collected.usage,
                noting_connections(None),
                noting_call_connection() as collected.connection,
                collecting_nested_calls() as collected.nested,
            ):
                raw = await tai42_app.tools.run_tool(tool, arguments, retry=bind.retry)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return BridgeCallResult(ok=False, error=error_text(exc))
        return BridgeCallResult(ok=True, result=to_jsonable_python(raw, fallback=str))

    async def _reach(self) -> list[tuple[str, Any]]:
        reach = set((await self._acting.bind()).reach)
        tools = await tai42_app.tools.get_tools()
        return [(name, tool) for name, tool in sorted(tools.items()) if name in reach]

    async def list(self) -> Sequence[BridgeTool]:
        """Every tool of the turn's reach as its name and one-line description."""
        return [
            BridgeTool(name=name, description=tool_line(getattr(tool, "description", None)))
            for name, tool in await self._reach()
        ]

    async def describe(self, name: str) -> BridgeToolDefinition:
        """One tool of the turn's reach with its schema; a tool outside it is refused."""
        for found, tool in await self._reach():
            if found == name:
                return BridgeToolDefinition(
                    name=name, description=tool_line(getattr(tool, "description", None)), schema=dict(tool.parameters)
                )
        raise ActRefusedError(_out_of_reach(name))

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        """The reach's tools ranked by a match of ``query`` over their names and descriptions."""
        try:
            return rank_reach(await self.list(), query, max_results)
        except ValueError as exc:
            raise ActRefusedError(str(exc)) from exc


__all__ = [
    "CONVERSION_CALL",
    "ActingTurn",
    "BridgeCallMade",
    "BridgeEndWriter",
    "BridgeEventWriter",
    "CallEnd",
    "InFlightCall",
    "SessionBridge",
    "end_bridge_call",
    "end_call",
    "end_calls_of_turn",
    "end_calls_with_the_hold",
    "lost_result",
    "run_among_calls",
    "stopped_result",
    "unstored_result",
]
