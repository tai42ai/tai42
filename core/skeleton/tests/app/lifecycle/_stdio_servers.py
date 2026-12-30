"""The real stdio MCP servers of one manifest entry, and what they left on disk."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.process_existence import process_exists
from tai42_kit.process_testing import kill_process
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S

_SERVER = Path(__file__).with_name("_stdio_mcp_server.py")


@dataclass
class StdioServers:
    """The servers started from :meth:`entry`; each names its pid under ``directory``."""

    directory: Path

    def entry(self, *options: str) -> TaiMCPConfig:
        args = [str(_SERVER), str(self.directory), *options]
        return TaiMCPConfig(title="srv", config=MCPConfig(command=sys.executable, args=args))

    @property
    def pids(self) -> set[int]:
        return {int(pid.name) for pid in (self.directory / "pids").iterdir()}

    @property
    def running(self) -> set[int]:
        return {pid for pid in self.pids if process_exists(pid)}

    @property
    def calls(self) -> int:
        """How many tool calls the servers received."""
        log = self.directory / "calls"
        return len(log.read_text().splitlines()) if log.exists() else 0

    def answer_calls(self) -> None:
        """Let every tool call, held until now, be answered."""
        (self.directory / "answer").touch()


@contextmanager
def stdio_servers_in(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[StdioServers]:
    """The real stdio servers of ``directory``, every start and connect budget the suite's own bound; one left is
    killed."""
    for budget in (
        "TAI_MCP_MCP_PROBE_TIMEOUT",
        "TAI_MCP_MCP_RELOAD_PROBE_TIMEOUT",
        "MCP_CLIENT_CONNECT_TIMEOUT_SECONDS",
    ):
        monkeypatch.setenv(budget, str(WAIT_TIMEOUT_S))
    reset_all_settings()
    (directory / "pids").mkdir()
    servers = StdioServers(directory)
    yield servers
    for pid in servers.running:
        kill_process(pid)


def end_every_bounded_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the client's connect bound to a time in which no server process comes up."""
    monkeypatch.setenv("MCP_CLIENT_CONNECT_TIMEOUT_SECONDS", "0.001")
    reset_all_settings()
