"""The ``claude_code`` kind as a server loads it: registered once by its package's import, with the engine left out."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from tai42_contract.agent_kinds import AgentKind
from tai42_contract.app import tai42_app
from tai42_skeleton.sessions.kind_registry import kind_item

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.connector import CONNECTOR

# A server's boot and a later reload, over the platform's own importer and registry, with no Agent SDK installed.
_SERVER = """\
import json, sys
from types import SimpleNamespace

class NoAgentSdk:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] == "claude_agent_sdk":
            raise ModuleNotFoundError("no claude_agent_sdk is installed")

sys.meta_path.insert(0, NoAgentSdk())

from tai42_contract.app import tai42_app
from tai42_skeleton.app.facets.registries import AgentKindsFacet
from tai42_skeleton.app.importer import import_or_reload_package
from tai42_skeleton.sessions import kind_registry

tai42_app.bind(SimpleNamespace(agent_kinds=AgentKindsFacet(SimpleNamespace(_manifest=None))))
passes = []
for _ in range(2):
    kind_registry.begin_staging()
    modules = import_or_reload_package("tai42_agents.claude_code")
    kind_registry.commit_staging()
    installed = [[one.kind.name, type(one.kind).__name__, one.description] for one in kind_registry.installed_kinds()]
    passes.append([installed, [name for name in modules if "engine" in name.split(".")]])
print(json.dumps(passes))
"""


def test_the_packages_import_registers_the_kind() -> None:
    kind = tai42_app.agent_kinds.get("claude_code")
    assert isinstance(kind, ClaudeCodeKind)
    assert isinstance(kind, AgentKind)


def test_the_kinds_item_ships_its_sign_in_connector() -> None:
    item = kind_item(ClaudeCodeKind())
    assert item.module == "tai42_agents.claude_code"
    assert item.connector == CONNECTOR


@pytest.mark.usefixtures("claude_deployment")
def test_a_server_boots_and_reloads_the_kind_without_the_agent_sdk() -> None:
    server = subprocess.run([sys.executable, "-c", _SERVER], capture_output=True, text=True)
    assert server.returncode == 0, server.stderr
    line = kind_item(ClaudeCodeKind()).description
    assert json.loads(server.stdout) == [[[["claude_code", "ClaudeCodeKind", line]], []]] * 2
