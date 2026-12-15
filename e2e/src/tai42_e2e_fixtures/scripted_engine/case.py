"""What one case scripts of the engine."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from engine.protocol import CLAUDE_AGENT_SDK_VERSION
from engine.tai_engine import session_workspace

from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine


def _nothing_to_do(_home: Path) -> None:
    return None


@dataclass(frozen=True, kw_only=True)
class EngineCase:
    """One case: what the engine does in its life, and the facts of it the case sets.

    ``play`` runs from the moment the daemon listens. One that returns leaves the engine up, one that
    raises ends it with a ``fatal``, and a ``shutdown`` cancels it.

    ``before_listen`` runs in the daemon, the lock held, before its socket is there, and is given the engine's
    home. One that blocks makes a start that lasts, one that raises a start that fails, one that ends the process a
    daemon that died.
    """

    play: Callable[[ScriptedEngine], Awaitable[None]]
    before_listen: Callable[[Path], None] = _nothing_to_do
    sdk_version: str = CLAUDE_AGENT_SDK_VERSION
    workspace: Path = field(default_factory=session_workspace)
