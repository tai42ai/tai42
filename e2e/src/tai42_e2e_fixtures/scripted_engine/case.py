"""What one case scripts of the engine."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from engine.protocol import CLAUDE_AGENT_SDK_VERSION

from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine


def _nothing_to_do(_home: Path) -> None:
    return None


@dataclass(frozen=True, kw_only=True)
class EngineCase:
    """One case: what the engine does in its life, and the facts of it the case sets.

    ``play`` runs from the moment the daemon listens. One that returns leaves the engine up, one that
    raises ends it with a ``fatal``, and a ``shutdown`` cancels it.

    ``before_listen`` runs in the daemon, the lock held, before its socket is there. One that blocks makes
    a start that lasts, one that raises a start that fails, one that ends the process a daemon that died.

    ``rewrite_transcript`` stands in for the transcript's redaction, where one is owed: it returns
    ``None`` once it succeeded, or what failed, as ``<type>: <message> at <path>``.

    Both are given the engine's home.
    """

    play: Callable[[ScriptedEngine], Awaitable[None]]
    before_listen: Callable[[Path], None] = _nothing_to_do
    rewrite_transcript: Callable[[Path], str | None] = _nothing_to_do
    sdk_version: str = CLAUDE_AGENT_SDK_VERSION
    workspace: Path = Path("/workspace")
