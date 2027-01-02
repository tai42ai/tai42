"""The ``SessionRuntime`` a holder hands its kind: the unbound runtime, and the two bound to a work and to a turn.

The unbound runtime's acts outside a turn are ``open_turn``, ``fail`` and ``engine_gone``; a ``bridge`` call or an
``ask`` there names no open work and is refused. A bound runtime's acts are attributed to its turn,
and an act through one whose work or turn has ended is refused. Every ``ask`` is raised as the session's:
of the running turn, of the bound work (stamped with the turn that started it) or of the bound turn.

The runtimes and the bridges they hand are the seam the kind calls the platform through: every member raises an
``ActRefusedError`` beneath it as the contract's ``HoldEnded`` where it is a ``LeftToNextHolderError``, else as
``RuntimeRefused``, its text the refusal's and the refusal its cause; any other raise reaches the kind unchanged.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Protocol, override

from pydantic import SecretStr
from tai42_contract.agent_kinds import (
    Acknowledged,
    AskExpiryAction,
    BridgeCallResult,
    BridgeTool,
    BridgeToolDefinition,
    ConnectionEntry,
    EngineOrigin,
    HoldEnded,
    KindEvent,
    RuntimeRefused,
    ToolBridge,
    TurnRuntime,
    WorkRuntime,
)
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.interactions.models.formats import AnswerFormat
from tai42_contract.sandbox import SandboxSession
from tai42_contract.sessions import AgentTemplate, SessionRecord

from tai42_skeleton.sessions.act_refusals import (
    ActRefusedError,
    LeftToNextHolderError,
    turn_ended_text,
    work_not_open_text,
)
from tai42_skeleton.sessions.actor.asks import AskSite
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.settings import sessions_settings


@contextmanager
def _refused_as_the_contract() -> Iterator[None]:
    """An ``ActRefusedError`` of the body raised as the contract's ``HoldEnded`` or ``RuntimeRefused``, it the cause."""
    try:
        yield
    except LeftToNextHolderError as left:
        raise HoldEnded(str(left)) from left
    except ActRefusedError as refusal:
        raise RuntimeRefused(str(refusal)) from refusal


class HolderActs(Protocol):
    """What the runtime asks of the holder that made it."""

    def bridge_for(self, *, work_id: str | None, turn: int | None) -> ToolBridge:
        """The bridge of the running turn, of an open work, or of an engine turn."""
        ...

    async def emit_for_work(self, work_id: str, event: KindEvent) -> None:
        """Write one event of an open work."""
        ...

    async def emit_for_turn(self, turn: int, event: KindEvent) -> None:
        """Write one event of an engine-originated turn."""
        ...

    async def end_engine_turn(self, turn: int, origin_kind: str | None) -> None:
        """End an engine-originated turn's events, ``origin_kind`` the event's kind the engine named by its end."""
        ...

    async def open_engine_turn(self, origin: EngineOrigin, frame_id: str) -> int:
        """Open, or take up, an engine-originated turn; its number."""
        ...

    async def fail_from_kind(self, code: str, message: str) -> None:
        """Write the kind's failure outside a turn as a ``fail`` command for the holder to execute."""
        ...

    async def report_engine_gone(self, message: str) -> None:
        """Take the kind's report that the engine up under the holder has ended."""
        ...

    async def logged_acknowledgement(self) -> Acknowledged:
        """What the log holds of the engine's frames."""
        ...

    def work_is_open(self, work_id: str) -> bool:
        """Whether ``work_id`` is open on the record."""
        ...

    async def raise_kind_ask(
        self,
        site: AskSite,
        question: str,
        answer_format: str,
        *,
        options: list[str] | None,
        schema: dict[str, Any] | None,
        expiry_at: datetime | None,
    ) -> str:
        """Raise the kind's ask at ``site`` as the session's; its id."""
        ...

    def turn_is_running(self, turn: int) -> bool:
        """Whether the engine-originated turn ``turn`` still runs or waits."""
        ...

    def work_turn(self, work_id: str) -> int:
        """The turn that started the open work ``work_id``."""
        ...


class _RefusingBridge(ToolBridge):
    """The bridge of an act that names nothing it may act as: every member refuses with ``message``."""

    def __init__(self, message: str) -> None:
        """Bind the bridge to the refusal every member raises."""
        self._message = message

    @override
    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        raise RuntimeRefused(self._message)

    @override
    async def list(self) -> Sequence[BridgeTool]:
        raise RuntimeRefused(self._message)

    @override
    async def describe(self, name: str) -> BridgeToolDefinition:
        raise RuntimeRefused(self._message)

    @override
    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        raise RuntimeRefused(self._message)


class _KindBridge:
    """The holder's bridge as the kind is handed it."""

    def __init__(self, bridge: ToolBridge) -> None:
        """Hand the kind the holder's ``bridge``."""
        self._bridge = bridge

    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        with _refused_as_the_contract():
            return await self._bridge.call(call_id, tool, arguments)

    async def list(self) -> Sequence[BridgeTool]:
        with _refused_as_the_contract():
            return await self._bridge.list()

    async def describe(self, name: str) -> BridgeToolDefinition:
        with _refused_as_the_contract():
            return await self._bridge.describe(name)

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        with _refused_as_the_contract():
            return await self._bridge.search(query, max_results)


class HolderRuntime:
    """The unbound runtime: present on every call of every holder."""

    def __init__(self, held: HeldSession, acts: HolderActs) -> None:
        """Bind the runtime to its held session and its holder."""
        self._held = held
        self._acts = acts
        self._event_result_max_bytes = sessions_settings().event_result_max_bytes

    @property
    def session(self) -> SessionRecord:
        """The session's record."""
        return self._held.record

    @property
    def template(self) -> AgentTemplate:
        """The template version the session is pinned to."""
        return self._held.template

    @property
    def event_result_max_bytes(self) -> int:
        """The bound of a ``background.finished`` event's ``result``."""
        return self._event_result_max_bytes

    @property
    def sandbox(self) -> SandboxSession:
        """The session's sandbox handle."""
        with _refused_as_the_contract():
            if self._held.sandbox is None:
                raise ActRefusedError(f"session {self._held.session_id} has no compute up")
            return self._held.sandbox

    @property
    def bridge(self) -> ToolBridge:
        """The tool bridge of the running turn; outside a turn every call is refused."""
        with _refused_as_the_contract():
            turn = self._held.turn
            if turn is None:
                return _RefusingBridge("bridge outside a turn names no open work")
            return _KindBridge(self._acts.bridge_for(work_id=None, turn=turn.number))

    @property
    def credentials(self) -> Mapping[str, SecretStr | ResolvedConnection]:
        """The kind's credentials resolved for this turn."""
        with _refused_as_the_contract():
            return dict(self._held.credentials)

    @property
    def connection_entries(self) -> Sequence[ConnectionEntry]:
        """The entries of the kind's connections setting resolved for this turn."""
        with _refused_as_the_contract():
            return tuple(self._held.connection_entries)

    async def ask(
        self,
        question: str,
        answer_format: AnswerFormat,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        expiry_at: datetime | None = None,
        on_expiry: AskExpiryAction,
        frame_id: str,
    ) -> str:
        """Raise an ask of the running turn; its id."""
        with _refused_as_the_contract():
            turn = self._held.turn
            if turn is None:
                raise ActRefusedError("ask outside a turn names no open work")
            site = AskSite(turn=turn.number, frame_id=frame_id, on_expiry=on_expiry)
            return await self._acts.raise_kind_ask(
                site, question, answer_format, options=options, schema=schema, expiry_at=expiry_at
            )

    def work(self, work_id: str) -> WorkRuntime:
        """This runtime bound to the open work ``work_id``."""
        with _refused_as_the_contract():
            if not self._acts.work_is_open(work_id):
                raise ActRefusedError(work_not_open_text(work_id))
            return _WorkRuntime(work_id, self._acts)

    async def open_turn(self, origin: EngineOrigin, frame_id: str) -> TurnRuntime:
        """Open a turn for an engine-originated event."""
        with _refused_as_the_contract():
            turn = await self._acts.open_engine_turn(origin, frame_id)
            return _TurnRuntime(turn, self._acts)

    async def acknowledged(self) -> Acknowledged:
        """What the log holds of the engine's frames now."""
        with _refused_as_the_contract():
            return await self._acts.logged_acknowledgement()

    @property
    def hold_ended(self) -> bool:
        """Whether the hold this session is held under has ended."""
        return self._held.hold.ended

    async def wait_hold_end(self) -> None:
        """Return once the hold this session is held under has ended."""
        await self._held.until_hold_ended()

    async def fail(self, code: str, message: str) -> None:
        """The kind's failure outside a turn: a ``fail`` command on the session's queue, executed by the holder."""
        with _refused_as_the_contract():
            await self._acts.fail_from_kind(code, message)

    async def engine_gone(self, message: str) -> None:
        """The kind's report that the engine up under this holder has ended, ``message`` the cause a person reads."""
        with _refused_as_the_contract():
            await self._acts.report_engine_gone(message)


class _WorkRuntime:
    """The runtime bound to one open work."""

    def __init__(self, work_id: str, acts: HolderActs) -> None:
        """Bind the runtime to the open work ``work_id`` and its holder."""
        self._work_id = work_id
        self._acts = acts

    def _refuse_closed(self) -> None:
        if not self._acts.work_is_open(self._work_id):
            raise ActRefusedError(work_not_open_text(self._work_id))

    @property
    def bridge(self) -> ToolBridge:
        """The tool bridge of the running turn; outside a turn every call is refused."""
        with _refused_as_the_contract():
            if not self._acts.work_is_open(self._work_id):
                return _RefusingBridge(work_not_open_text(self._work_id))
            return _KindBridge(self._acts.bridge_for(work_id=self._work_id, turn=None))

    async def emit(self, event: KindEvent) -> None:
        """Write one event of the bound work or turn."""
        with _refused_as_the_contract():
            await self._acts.emit_for_work(self._work_id, event)

    async def ask(
        self,
        question: str,
        answer_format: AnswerFormat,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        expiry_at: datetime | None = None,
        on_expiry: AskExpiryAction,
        frame_id: str,
    ) -> str:
        """Raise an ask of the bound work, stamped with the turn that started it; its id."""
        with _refused_as_the_contract():
            self._refuse_closed()
            site = AskSite(
                turn=self._acts.work_turn(self._work_id), work_id=self._work_id, frame_id=frame_id, on_expiry=on_expiry
            )
            return await self._acts.raise_kind_ask(
                site, question, answer_format, options=options, schema=schema, expiry_at=expiry_at
            )


class _TurnRuntime:
    """The runtime bound to an engine-originated turn while it runs or waits."""

    def __init__(self, turn: int, acts: HolderActs) -> None:
        """Bind the runtime to the engine-originated turn ``turn`` and its holder."""
        self._turn = turn
        self._acts = acts

    @property
    def turn(self) -> int:
        """The bound turn's number."""
        return self._turn

    @property
    def bridge(self) -> ToolBridge:
        """The tool bridge of the running turn; outside a turn every call is refused."""
        with _refused_as_the_contract():
            if not self._acts.turn_is_running(self._turn):
                return _RefusingBridge(turn_ended_text(self._turn))
            return _KindBridge(self._acts.bridge_for(work_id=None, turn=self._turn))

    async def emit(self, event: KindEvent) -> None:
        """Write one event of the bound work or turn."""
        with _refused_as_the_contract():
            await self._acts.emit_for_turn(self._turn, event)

    async def end(self, origin_kind: str | None = None) -> None:
        """End the bound turn's events; ``origin_kind`` is the event's kind the engine named by the turn's end."""
        with _refused_as_the_contract():
            if self._acts.turn_is_running(self._turn):
                await self._acts.end_engine_turn(self._turn, origin_kind)

    async def ask(
        self,
        question: str,
        answer_format: AnswerFormat,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        expiry_at: datetime | None = None,
        on_expiry: AskExpiryAction,
        frame_id: str,
    ) -> str:
        """Raise an ask of the bound turn; its id."""
        with _refused_as_the_contract():
            if not self._acts.turn_is_running(self._turn):
                raise ActRefusedError(turn_ended_text(self._turn))
            site = AskSite(turn=self._turn, frame_id=frame_id, on_expiry=on_expiry)
            return await self._acts.raise_kind_ask(
                site, question, answer_format, options=options, schema=schema, expiry_at=expiry_at
            )


__all__ = ["HolderActs", "HolderRuntime"]
