"""The scripted engine every fake kind runs: no model, each turn answered from its script.

``build`` writes the template's agent file at the workspace's root; a turn answers its input's
text back as one message, then its usage. Every event carries the engine's own frame id, counted
per session.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from itertools import count

from pydantic import BaseModel, ConfigDict
from tai42_contract.agent_kinds import (
    Acknowledged,
    AskOutcome,
    EngineState,
    FinalMessage,
    KindCapabilities,
    KindEvent,
    MessageFinalEvent,
    ResolvedInput,
    RewindResult,
    SessionRuntime,
    ShutdownResult,
    TurnUsage,
    UsageEvent,
)
from tai42_contract.sandbox.base import SessionSandbox
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import AgentTemplate, SessionRecord

#: The file the agent file is written to, at the workspace's root.
AGENT_FILE = "AGENTS.md"

#: The image the scripted engine runs in; it runs nothing of its own.
SCRIPTED_IMAGE = "python:3.13-slim"


class ScriptSettings(BaseModel):
    """The settings a template gives the scripted engine: the prefix of each answer."""

    model_config = ConfigDict(extra="forbid")

    reply_prefix: str = "echo: "


class ScriptedKind:
    """One fake kind: its declaration as the plug point names it, and the scripted engine."""

    capabilities = KindCapabilities()
    kind_settings_schema = ScriptSettings
    remove: Callable[[SessionRecord], Awaitable[None]] | None = None
    state_lifetime_seconds: Callable[[], int] | None = None

    def __init__(
        self,
        name: str,
        *,
        credential_settings: list[str],
        connections_setting: str | None = None,
        signin_connector: str | None = None,
        signin_fallback_setting: str | None = None,
        skills_path: str = ".skills",
    ) -> None:
        self.name = name
        self.credential_settings = credential_settings
        self.connections_setting = connections_setting
        self.signin_connector = signin_connector
        self.signin_fallback_setting = signin_fallback_setting
        self.skills_path = skills_path
        self._frames: dict[str, count[int]] = {}

    def engine_hosts(self) -> list[str]:
        return []

    def _frame(self, rt: SessionRuntime) -> str:
        return f"{rt.session.id}:{next(self._frames.setdefault(rt.session.id, count(1)))}"

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        return PreparedEnvironment(image=SCRIPTED_IMAGE, home_path="/root")

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: AgentTemplate | None) -> None:
        await rt.sandbox.put_file(AGENT_FILE, template.instructions.encode())

    async def start(self, rt: SessionRuntime) -> None:
        return None

    async def place_credentials(self, rt: SessionRuntime) -> None:
        return None

    async def attach(self, rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "idle"

    async def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        settings = ScriptSettings.model_validate(rt.template.kind_settings)
        text = f"{settings.reply_prefix}{turn_input.text or ''}"
        yield MessageFinalEvent(frame_id=self._frame(rt), data=FinalMessage(text=text))
        yield UsageEvent(frame_id=self._frame(rt), data=TurnUsage(input_tokens=0, output_tokens=0, cost_usd=0))

    async def answer(self, rt: SessionRuntime, ask_id: str, outcome: AskOutcome) -> None:
        return None

    async def interrupt(self, rt: SessionRuntime) -> None:
        return None

    async def fork(self, rt: SessionRuntime, source: SessionSandbox, turn: int | None) -> None:
        return None

    async def rewind(self, rt: SessionRuntime, turn: int) -> RewindResult:
        return RewindResult(files_restored=False)

    async def shutdown(self, rt: SessionRuntime) -> ShutdownResult:
        return ShutdownResult()


__all__ = ["AGENT_FILE", "ScriptSettings", "ScriptedKind"]
