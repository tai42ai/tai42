"""``SessionRuntime`` — what the platform gives a kind, and nothing else.

The unbound runtime serves calls outside a turn; ``work(work_id)`` binds it to one open work and
``open_turn`` returns the runtime bound to an engine-originated turn. A bound runtime's acts are
attributed to its turn; an act through one whose work or turn has ended is refused. Every refusal raised at a call of
a runtime or of its bridge is a :class:`~tai42_contract.agent_kinds.errors.HoldEnded` or a
:class:`~tai42_contract.agent_kinds.errors.RuntimeRefused`, carrying the refusal's text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from tai42_contract.agent_kinds.acknowledged import Acknowledged
from tai42_contract.agent_kinds.connection_entries import ConnectionEntry
from tai42_contract.agent_kinds.events import KindEvent
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.interactions.models.formats import AnswerFormat
from tai42_contract.sandbox.base import SessionSandbox
from tai42_contract.sessions.record import SessionRecord
from tai42_contract.sessions.template import AgentTemplate

#: What an ask does at its expiry: the turn goes on, or the turn is stopped.
AskExpiryAction = Literal["resume", "kill"]


class BridgeTool(BaseModel):
    """A tool of the session's reach: its name and one-line description, never its schema."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    description: str


class BridgeToolDefinition(BridgeTool):
    """A tool's full definition, loaded when the engine needs it."""

    input_schema: dict[str, Any] = Field(alias="schema")

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, serialize_by_alias=True)


class BridgeCallResult(BaseModel):
    """A bridge call's end: the tool's ``result`` where ``ok``, else the ``error``.

    A call answered again from the log whose ``result`` the log could not hold is not ``ok``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    result: Any = None
    error: str | None = None
    cost_usd: float | None = None


class EngineOrigin(BaseModel):
    """An engine-originated turn's origin: ``kind`` is the vendor's own word for the event, opaque to the platform.

    ``kind`` is ``None`` where the engine has not named the event's kind by the frame that opens the turn.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["engine"] = "engine"
    kind: str | None = Field(min_length=1)


class ToolReach(Protocol):
    """A reach's three forms: its tools by name and one line, one tool's definition, and a search over them."""

    async def list(self) -> Sequence[BridgeTool]:
        """Every tool of the reach."""
        ...

    async def describe(self, name: str) -> BridgeToolDefinition:
        """One tool's full definition."""
        ...

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        """The reach's tools ranked by a text match over name and description."""
        ...


class ToolBridge(ToolReach, Protocol):
    """The in-process tool bridge over the session's reach, under the acting turn's identity."""

    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        """Run ``tool``; ``call_id`` is the kind's id of the engine's call, unique in the session."""
        ...


class Asker(Protocol):
    """A runtime's ask: the question goes to the session's person, its end comes back through ``kind.answer``."""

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
        """Raise an ask and return its id; ``frame_id`` is the engine frame that asks.

        A kind's ``answer_format`` is ``text``, ``confirm``, ``select`` or ``form``; ``external`` and ``free`` are never
        a kind's.
        """
        ...


class WorkRuntime(Asker, Protocol):
    """The runtime bound to one open work: each act attributed to the turn that started the work."""

    @property
    def bridge(self) -> ToolBridge:
        """The tool bridge, under the identity of the turn that started the work."""
        ...

    async def emit(self, event: KindEvent) -> None:
        """Write one of the work's events to the log."""
        ...


class TurnRuntime(Asker, Protocol):
    """The runtime bound to an engine-originated turn while it runs or waits."""

    @property
    def turn(self) -> int:
        """The turn's number."""
        ...

    @property
    def bridge(self) -> ToolBridge:
        """The tool bridge, under the turn's identity."""
        ...

    async def emit(self, event: KindEvent) -> None:
        """Write one of the turn's events to the log."""
        ...

    async def end(self, origin_kind: str | None = None) -> None:
        """End the turn's events, after its ``usage``.

        ``origin_kind`` is the event's kind the engine named by the turn's end, for a turn opened with
        none; for a turn whose origin names its kind it is read into nothing.
        """
        ...


class SessionRuntime(Asker, Protocol):
    """The unbound runtime, present on every call of every holder; every member is read-only."""

    @property
    def session(self) -> SessionRecord:
        """The session's record."""
        ...

    @property
    def template(self) -> AgentTemplate:
        """The template version the session is pinned to."""
        ...

    @property
    def event_result_max_bytes(self) -> int:
        """The bound of a ``background.finished`` event's ``result``."""
        ...

    @property
    def sandbox(self) -> SessionSandbox:
        """The session's narrowed sandbox handle, its ``policy`` among it."""
        ...

    @property
    def bridge(self) -> ToolBridge:
        """The tool bridge, under the running turn's identity."""
        ...

    @property
    def credentials(self) -> Mapping[str, SecretStr | ResolvedConnection]:
        """The kind's credential settings' values, its sign-in credential and its shared connections.

        Each by setting name, connector id or connection id.
        """
        ...

    @property
    def connection_entries(self) -> Sequence[ConnectionEntry]:
        """The entries of the kind's connections setting as validated at this turn's resolution, in the value's order.

        Each is an instance of the kind's declared entry class and its ``connection_id`` a key of
        ``credentials``; empty where the setting is unset, lists none, or the kind declares none.
        """
        ...

    def work(self, work_id: str) -> WorkRuntime:
        """This runtime bound to the open work ``work_id``; an id that is not open is refused."""
        ...

    async def open_turn(self, origin: EngineOrigin, frame_id: str) -> TurnRuntime:
        """Open a turn for an engine-originated event and return the runtime bound to it."""
        ...

    async def fail(self, code: str, message: str) -> None:
        """Record the kind's own failure outside a turn; the session enters ``failed``.

        Never the end of an engine that was up, which is ``engine_gone``.
        """
        ...

    async def engine_gone(self, message: str) -> None:
        """Report that the engine up under this holder has ended, ``message`` the cause a person reads.

        Called inside a turn or between turns; the compute is kept. A call during ``start`` is refused; one during
        ``shutdown``, after the holder's shutdown, or a second report of one end changes nothing. A report during
        ``attach`` makes its answer ``gone``.
        """
        ...

    async def acknowledged(self) -> Acknowledged:
        """What the log holds of the engine's frames now.

        What ``attach`` is handed, for a kind that joins its engine again by itself.
        """
        ...

    @property
    def hold_ended(self) -> bool:
        """Whether the hold this runtime's acts go through has ended.

        From then every act through it is left to the next holder.
        """
        ...

    async def wait_hold_end(self) -> None:
        """Return once the hold this runtime's acts go through has ended, at once where it has."""
        ...


__all__ = [
    "AskExpiryAction",
    "Asker",
    "BridgeCallResult",
    "BridgeTool",
    "BridgeToolDefinition",
    "EngineOrigin",
    "SessionRuntime",
    "ToolBridge",
    "ToolReach",
    "TurnRuntime",
    "WorkRuntime",
]
