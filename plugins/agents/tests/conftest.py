"""Bind a recording app to the ``tai42_app`` handle before any test module imports.

The ``claude_code`` kind's module registers its kind through ``tai42_app.agent_kinds.register``
at import time, as the host binds the app and then imports the module the manifest names. The
recording facets mirror the contract app protocols the kind reaches through the handle:

* ``agent_kinds`` (``AppAgentKinds``) — ``register`` stores the kind by name, once; ``get``
  returns it, or ``None``.
* ``storage`` (``AppStorage``) — holds the ``resource_manager`` a test sets for the stored
  files it serves; none is set by default, so an unset read fails loudly.
* ``tools`` (``AppTools``) — the tools a test holds by name; none by default.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from tai42_contract.agent_kinds import AgentKind
from tai42_contract.app import tai42_app

if TYPE_CHECKING:
    from ._engine_home import EngineHome


class RecordingAgentKinds:
    """An ``AppAgentKinds`` impl that stores the registered kinds by name."""

    def __init__(self) -> None:
        self.registry: dict[str, AgentKind] = {}

    def register(self, kind: AgentKind) -> None:
        if kind.name in self.registry:
            raise ValueError(f"agent kind {kind.name} is already registered")
        self.registry[kind.name] = kind

    def get(self, name: str) -> AgentKind | None:
        return self.registry.get(name)


class RecordingStorage:
    """An ``AppStorage`` impl whose ``resource_manager`` a test sets."""

    resource_manager: Any = None


class RecordingTools:
    """An ``AppTools`` impl that answers for the tools a test ``held`` by name, each its input schema."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, Any]] = {}

    async def has_tool(self, key: str) -> bool:
        return key in self.held

    async def get_tool(self, key: str) -> Any:
        return SimpleNamespace(name=key, parameters=self.held[key])


class RecordingApp:
    agent_kinds = RecordingAgentKinds()
    storage = RecordingStorage()
    tools = RecordingTools()


#: The base image the ``claude_deployment`` fixture sets.
CLAUDE_BASE_IMAGE = "registry.example/claude@sha256:" + "a" * 64

APP = RecordingApp()
tai42_app.bind(APP)


@pytest.fixture
def claude_deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A deployment that sets the ``claude_code`` kind's base image and no other setting of it."""
    from tai42_agents.claude_code.engine.env_prefix import ENV_PREFIX
    from tai42_agents.claude_code.settings import claude_code_settings

    for name in [name for name in os.environ if name.upper().startswith(ENV_PREFIX)]:
        monkeypatch.delenv(name)
    monkeypatch.setenv(f"{ENV_PREFIX}BASE_IMAGE", CLAUDE_BASE_IMAGE)
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


@pytest.fixture
def daemon_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EngineHome]:
    from ._engine_home import EngineHome

    # A socket's path is bounded by the kernel: the tests name it from the home, as the engine does.
    monkeypatch.chdir(tmp_path)
    home = EngineHome(tmp_path)
    yield home
    home.end()
