"""``AgentKind`` — the plug point a plugin item of kind ``agent-kind`` implements.

The platform owns the session; the kind owns what runs inside its sandbox session during a turn.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from tai42_contract.agent_kinds.acknowledged import Acknowledged
from tai42_contract.agent_kinds.connection_entries import ConnectionsSetting
from tai42_contract.agent_kinds.events import KindEvent
from tai42_contract.agent_kinds.inputs import ResolvedInput
from tai42_contract.agent_kinds.outcomes import AskOutcome, RewindResult, ShutdownResult
from tai42_contract.agent_kinds.runtime import SessionRuntime
from tai42_contract.sandbox.base import SessionSandbox
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions.record import SessionRecord
from tai42_contract.sessions.template import AgentTemplate

#: What ``attach`` finds: the engine producing the acknowledged turn's events, up between turns, or not answering.
EngineState = Literal["mid_turn", "idle", "gone"]


class KindCapabilities(BaseModel):
    """What a kind's engine can do: read images, answer a structured value, run a template's own image."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    images: bool = False
    structured_output: bool = False
    custom_image: bool = False


@runtime_checkable
class AgentKind(Protocol):
    """One kind of agent, registered by the import of its item's module.

    ``skills_path`` is relative to ``/workspace`` and stays inside it; ``signin_connector`` names a
    connector the kind's own item ships; ``signin_fallback_setting`` is the one its item declares;
    no setting is named in two of ``credential_settings``, ``connections_setting.name`` and
    ``signin_fallback_setting``. ``connections_setting`` is ``None`` for an engine that uses no
    shared connection. ``engine_hosts`` answers ``[]`` for an engine that runs outside the session
    or dials nothing; ``remove`` and ``state_lifetime_seconds`` are ``None`` for a kind that keeps
    nothing of a session outside its two disks.
    """

    @property
    def name(self) -> str:
        """The item's name."""
        ...

    @property
    def capabilities(self) -> KindCapabilities:
        """What the engine can do."""
        ...

    @property
    def kind_settings_schema(self) -> type[BaseModel]:
        """The schema a template's ``kind_settings`` validate against."""
        ...

    @property
    def skills_path(self) -> str:
        """The directory under ``/workspace`` the engine reads skills from."""
        ...

    @property
    def credential_settings(self) -> list[str]:
        """The settings whose values every turn is handed as ``rt.credentials``."""
        ...

    @property
    def connections_setting(self) -> ConnectionsSetting | None:
        """The setting whose value lists the shared connections the engine uses, and its entries' schema."""
        ...

    @property
    def signin_connector(self) -> str | None:
        """The connector of the person's own sign-in for the engine."""
        ...

    @property
    def signin_fallback_setting(self) -> str | None:
        """The setting a turn runs under where the owner has no sign-in connection."""
        ...

    @property
    def engine_hosts(self) -> Callable[[], list[str]]:
        """The host names the engine dials for its own work."""
        ...

    @property
    def remove(self) -> Callable[[SessionRecord], Awaitable[None]] | None:
        """Ends what the kind keeps of a session outside its disks."""
        ...

    @property
    def state_lifetime_seconds(self) -> Callable[[], int] | None:
        """The least time the kind's store keeps a session's state."""
        ...

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        """The kind's engine base plus the template's ``environment``, with the image user's ``home_path``."""
        ...

    async def build(self, rt: SessionRuntime, template: AgentTemplate, previous: list[AgentTemplate]) -> None:
        """Write the kind's files for ``template``.

        ``previous`` holds the documents whose files may stand in the workspace: the one the last completed build
        wrote, then each version a build started since and did not finish, oldest first; ``[]`` where no build wrote.
        """
        ...

    async def start(self, rt: SessionRuntime) -> None:
        """Bring the engine up."""
        ...

    async def place_credentials(self, rt: SessionRuntime) -> None:
        """Place ``rt.credentials`` for the engine through the exec channel."""
        ...

    async def attach(self, rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        """Re-establish the listener to an engine already up, acknowledging what the log holds.

        A report of the engine's end during the call (``rt.engine_gone``) is read as ``gone``.
        """
        ...

    def turn(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        """Run one turn of an input; its events end with the turn's ``usage``.

        The input's ``unseen`` lines go into the engine's conversation before its text, each as said by its role.
        """
        ...

    async def answer(self, rt: SessionRuntime, ask_id: str, outcome: AskOutcome) -> None:
        """Hand the engine an ask's end."""
        ...

    async def interrupt(self, rt: SessionRuntime) -> None:
        """End the running turn early."""
        ...

    async def fork(self, rt: SessionRuntime, source: SessionSandbox, turn: int | None) -> None:
        """Carry the source session's engine state before ``turn`` (``None``: as it stands) into this session."""
        ...

    async def rewind(self, rt: SessionRuntime, turn: int) -> RewindResult:
        """Resume the engine from before ``turn`` started; a refusal raises with the kind's text.

        Idempotent: a call again for the same turn finishes an act left unfinished and reports a finished
        one's result, nothing done twice. A refusal before anything of the act moved leaves the
        conversation and the files as they were; one after the engine ended inside the act, or where the
        kind cannot read what the act left, names in its text what may have moved and that a rewind to
        the same turn finishes it. The engine's end itself is ``rt.engine_gone``, never ``rt.fail``.
        """
        ...

    async def shutdown(self, rt: SessionRuntime) -> ShutdownResult:
        """Bring the engine down; idempotent.

        The engine's end here is the shutdown's own work, reported in its result: a ``rt.engine_gone``
        during the call changes nothing.
        """
        ...


__all__ = ["AgentKind", "EngineState", "KindCapabilities"]
