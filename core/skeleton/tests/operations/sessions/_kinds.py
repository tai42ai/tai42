"""Neutral agent kinds for the sessions operation's tests: declarations only, no engine."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator
from tai42_contract.agent_kinds import (
    Acknowledged,
    AskOutcome,
    ConnectionEntries,
    ConnectionEntry,
    ConnectionsSetting,
    EngineState,
    KindCapabilities,
    KindEvent,
    ResolvedInput,
    RewindResult,
    SessionRuntime,
    ShutdownResult,
)
from tai42_contract.plugins import PluginItem, PluginItemKind
from tai42_contract.sandbox.base import SessionSandbox
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import AgentTemplate, SessionRecord


class NeutralSettings(BaseModel):
    """A kind's settings: one bounded number."""

    model_config = ConfigDict(extra="forbid")

    depth: int = 1


class LabelledEntry(ConnectionEntry):
    """A kind's entry: the connection's id and a label of the kind's own."""

    label: str


class LabelledEntries(ConnectionEntries, frozen=True):
    """A kind's entries, each label named once."""

    root: list[LabelledEntry]

    @model_validator(mode="after")
    def _labels_named_once(self) -> LabelledEntries:
        labels = [entry.label for entry in self.root]
        for label in labels:
            if labels.count(label) > 1:
                raise ValueError(f"label {label} is named twice")
        return self


NO_EVENTS: tuple[KindEvent, ...] = ()

#: What a neutral kind's engine can do unless a test names otherwise: read images.
NEUTRAL_CAPABILITIES = KindCapabilities(images=True)


async def kind_events(*, then: BaseException | None = None) -> AsyncIterator[KindEvent]:
    """A turn that writes no event and ends, or raises ``then`` where one is given."""
    for event in NO_EVENTS:
        yield event
    if then is not None:
        raise then


class NeutralKind:
    """A kind whose engine the tests never run."""

    kind_settings_schema = NeutralSettings
    remove: Callable[[SessionRecord], Awaitable[None]] | None = None
    state_lifetime_seconds: Callable[[], int] | None = None

    def __init__(
        self,
        name: str = "neutral",
        *,
        skills_path: str = ".skills",
        connections_setting: ConnectionsSetting | None = None,
        signin_connector: str | None = None,
        signin_fallback_setting: str | None = None,
        capabilities: KindCapabilities = NEUTRAL_CAPABILITIES,
    ) -> None:
        self.name = name
        self.capabilities = capabilities
        self.credential_settings = ["NEUTRAL_KEY"]
        self.skills_path = skills_path
        self.connections_setting = connections_setting
        self.signin_connector = signin_connector
        self.signin_fallback_setting = signin_fallback_setting

    def engine_hosts(self) -> list[str]:
        return []

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        return PreparedEnvironment(image="neutral:1", home_path="/home/neutral")

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        return None

    async def start(self, rt: SessionRuntime) -> None:
        return None

    async def place_credentials(self, rt: SessionRuntime) -> None:
        return None

    async def attach(self, rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "gone"

    def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        return kind_events()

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


def kind_item(
    name: str = "neutral", *, connector: dict[str, Any] | None = None, signin_fallback_setting: str | None = None
) -> PluginItem:
    """The ``agent-kind`` item a neutral kind is registered with."""
    return PluginItem.model_validate(
        {
            "kind": PluginItemKind.AGENT_KIND,
            "name": name,
            "module": "tests.operations.sessions._kinds",
            "description": f"The {name} kind.",
            **({"connector": connector} if connector is not None else {}),
            **({"signin_fallback_setting": signin_fallback_setting} if signin_fallback_setting is not None else {}),
        }
    )


#: A connector block an item may ship: one ``form`` way of one secret field.
SIGNIN_CONNECTOR: dict[str, Any] = {
    "id": "neutral_signin",
    "ways": [
        {
            "id": "form",
            "label": "Key",
            "credential": {
                "kind": "form",
                "fields": [{"key": "token", "label": "Token", "target": "env", "secret": True}],
            },
        }
    ],
}
