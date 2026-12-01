"""The tool bridge: an engine's call of a platform tool, run through ``run_tool`` as a nested call of its turn's run.

The call runs under the acting turn's bind — its door, its bound identity — its thread the session;
``list``, ``describe`` and ``search`` read the bind's tool reach, and a call of a tool outside it is refused;
``bridge.call`` and ``bridge.result`` record it in the log, its entry on the turn's row ``calls``
holds its attempts, cost and connection. Every end a call has — its dispatch's, its turn's stop, the
take-over of its lost holder — is ``end_bridge_call``. A call whose ``call_id`` the log already
answers is not run again: the logged result is returned.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic_core import to_jsonable_python
from tai42_contract.agent_kinds import BridgeCallResult, BridgeTool, BridgeToolDefinition
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.monitoring import TokenUsage
from tai42_contract.states import StateContext
from tai42_contract.tools import collect_dispatch_usage
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.runs.chokepoint import summed_usage
from tai42_skeleton.runs.connections_used import noting_connections
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor.held import TurnBind
from tai42_skeleton.sessions.actor.turn_binds import TurnUnboundError
from tai42_skeleton.sessions.settings import tool_search_settings
from tai42_skeleton.tools.dispatch_scope import collecting_call_attempts, nested_in_open_run

#: Writes one bridge event of the acting turn: ``(event, data)``.
BridgeEventWriter = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class BridgeCallMade:
    """A bridge call as its ``bridge.call`` names it: its id, its tool and its arguments' digest."""

    call_id: str
    name: str
    arguments_digest: str


@dataclass
class InFlightCall:
    """A turn's call whose dispatch runs; ``stopped`` once its turn's stop ended it."""

    made: BridgeCallMade
    task: asyncio.Task[BridgeCallResult]
    stopped: bool = False


@dataclass
class ActingTurn:
    """The turn a bridge call acts for: its session, number and row, and its bind read when an act needs it."""

    session_id: str
    number: int
    run_id: str
    bind: Callable[[], Awaitable[TurnBind]]
    in_flight: dict[str, InFlightCall] = field(default_factory=dict)


def arguments_digest(arguments: Mapping[str, Any]) -> str:
    """The digest a call's entry names its arguments by."""
    return hashlib.sha256(json.dumps(to_jsonable_python(arguments), sort_keys=True).encode()).hexdigest()


def stopped_result(call_id: str) -> BridgeCallResult:
    """The result of a call its turn's stop ended."""
    return BridgeCallResult(ok=False, error=f"call {call_id} was stopped")


def lost_result(call_id: str) -> BridgeCallResult:
    """The result of a call whose holder was lost before its end."""
    return BridgeCallResult(ok=False, error=f"call {call_id} was lost with its worker")


async def end_bridge_call(
    write_event: BridgeEventWriter,
    run_id: str,
    made: BridgeCallMade,
    result: BridgeCallResult,
    *,
    attempts: list[dict[str, Any]] | None = None,
    connection: dict[str, Any] | None = None,
) -> None:
    """End a call: its ``bridge.result`` in the log, then its entry on the ``calls`` of its turn's row ``run_id``.

    A figure the call never reported is the entry's absent value: no attempts, no cost, no connection.
    """
    data: dict[str, Any] = {"call_id": made.call_id, "name": made.name, "ok": result.ok}
    if result.ok:
        data["result"] = result.result
    else:
        data["error"] = result.error
    if result.cost_usd is not None:
        data["cost_usd"] = result.cost_usd
    await write_event("bridge.result", data)
    entry: dict[str, Any] = {
        "call_id": made.call_id,
        "name": made.name,
        "arguments_digest": made.arguments_digest,
        "ok": result.ok,
        "result" if result.ok else "error": result.result if result.ok else result.error,
        "attempts": attempts if attempts is not None else [],
        "cost_usd": result.cost_usd,
        "connection": connection,
    }
    await get_run_index_store().append_call(run_id, entry)


@dataclass
class _Collected:
    """What a call's dispatch collected for its entry: its attempts and the connection it used."""

    attempts: list[dict[str, Any]] = field(default_factory=list)
    connection: dict[str, Any] | None = None


class SessionBridge:
    """The bridge of one acting turn, or of one open work under the turn that started it."""

    def __init__(
        self,
        acting: ActingTurn,
        *,
        logged_result: Callable[[str], Awaitable[BridgeCallResult | None]],
        write_event: BridgeEventWriter,
        work_id: str | None = None,
    ) -> None:
        """Bind the bridge to its acting turn and the log's two writers."""
        self._acting = acting
        self._logged_result = logged_result
        self._write = write_event
        self._work_id = work_id

    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        """Run ``tool`` once for the engine's call ``call_id``; a call the log answers is answered from it."""
        logged = await self._logged_result(call_id)
        if logged is not None:
            return logged
        await self._write("bridge.call", {"call_id": call_id, "name": tool, "arguments": to_jsonable_python(arguments)})
        made = BridgeCallMade(call_id=call_id, name=tool, arguments_digest=arguments_digest(arguments))
        collected = _Collected()
        in_flight = InFlightCall(made=made, task=asyncio.create_task(self._dispatch(tool, dict(arguments), collected)))
        if self._work_id is None:
            self._acting.in_flight[call_id] = in_flight
        try:
            result = await in_flight.task
        except asyncio.CancelledError:
            if in_flight.stopped:
                return stopped_result(call_id)
            raise
        finally:
            self._acting.in_flight.pop(call_id, None)
        if in_flight.stopped:
            return stopped_result(call_id)
        await end_bridge_call(
            self._write,
            self._acting.run_id,
            made,
            result,
            attempts=collected.attempts,
            connection=collected.connection,
        )
        return result

    async def _dispatch(self, tool: str, arguments: dict[str, Any], collected: _Collected) -> BridgeCallResult:
        acting = self._acting
        connections: list[ResolvedConnection] = []
        try:
            bind = await acting.bind()
        except TurnUnboundError as exc:
            return BridgeCallResult(ok=False, error=str(exc))
        if tool not in bind.reach:
            return BridgeCallResult(ok=False, error=f"tool {tool} is not in the session's reach")
        context = StateContext(door=bind.door, candidates=None, thread=acting.session_id, run=acting.run_id)
        usage: list[TokenUsage] = []
        try:
            with (
                execution_identity_scope(bind.identity),
                state_context(context),
                nested_in_open_run(),
                collecting_call_attempts() as collected.attempts,
                collect_dispatch_usage() as usage,
                noting_connections(connections.append),
            ):
                raw = await tai42_app.tools.run_tool(tool, arguments)
            result = BridgeCallResult(ok=True, result=to_jsonable_python(raw, fallback=str))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = BridgeCallResult(ok=False, error=str(exc) or type(exc).__name__)
        if connections:
            collected.connection = {"connection_id": connections[0].id, "shared": connections[0].shared}
        return result.model_copy(update={"cost_usd": summed_usage(usage).cost_usd})

    async def _reach(self) -> list[tuple[str, Any]]:
        reach = set((await self._acting.bind()).reach)
        tools = await tai42_app.tools.get_tools()
        return [(name, tool) for name, tool in sorted(tools.items()) if name in reach]

    async def list(self) -> Sequence[BridgeTool]:
        """Every tool of the turn's reach as its name and one-line description."""
        return [BridgeTool(name=name, description=_one_line(tool)) for name, tool in await self._reach()]

    async def describe(self, name: str) -> BridgeToolDefinition:
        """One tool of the turn's reach with its schema."""
        for found, tool in await self._reach():
            if found == name:
                return BridgeToolDefinition(name=name, description=_one_line(tool), schema=dict(tool.parameters))
        raise LookupError(f"tool {name} is not in the session's reach")

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        """The reach's tools ranked by a match of ``query`` over their names and descriptions."""
        limit = max_results if max_results is not None else tool_search_settings().search_max_results
        words = [word for word in query.lower().split() if word]
        scored: list[tuple[int, BridgeTool]] = []
        for entry in await self.list():
            text = f"{entry.name} {entry.description}".lower()
            score = sum(text.count(word) for word in words)
            if score:
                scored.append((score, entry))
        scored.sort(key=lambda pair: (-pair[0], pair[1].name))
        return [entry for _, entry in scored[:limit]]


def _one_line(tool: Any) -> str:
    description = (getattr(tool, "description", None) or "").strip()
    return description.splitlines()[0] if description else ""


__all__ = [
    "ActingTurn",
    "BridgeCallMade",
    "BridgeEventWriter",
    "InFlightCall",
    "SessionBridge",
    "arguments_digest",
    "end_bridge_call",
    "lost_result",
    "stopped_result",
]
