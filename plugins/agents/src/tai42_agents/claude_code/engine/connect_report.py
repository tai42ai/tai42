"""What a connect could not load, as Claude Code reports it: its MCP servers and its plugins."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

from .error_codes import ErrorCode

_FAILED: Final = frozenset({"failed", "needs-auth"})
_PENDING: Final = "pending"


class ConnectReport:
    """The report of the subprocess connected last, and the servers it left connecting."""

    def __init__(self, report: Callable[[ErrorCode, str], None]) -> None:
        """Hand each failure to ``report``, as its code and its text."""
        self._report = report
        self._is_awaited = False
        self._pending: set[str] = set()

    def expect(self) -> None:
        """Await the report of a subprocess just connected."""
        self._is_awaited = True
        self._pending = set()

    def read(self, init: Mapping[str, Any]) -> None:
        """Read the first ``init`` of a subprocess; it writes one at each turn, and the later ones change nothing."""
        if not self._is_awaited:
            return
        self._is_awaited = False
        for server in init.get("mcp_servers", []):
            self._read_server(server["name"], server["status"], said=None)
        for plugin in init.get("plugin_errors", []):
            text = f"the template's plugin {plugin['plugin']} did not load: {plugin['message']}"
            self._report(ErrorCode.PLUGIN_LOAD_FAILED, text)

    async def ask_again(self, ask_status: Callable[[], Awaitable[Mapping[str, Any] | None]]) -> None:
        """Ask where the servers still connecting stand now, where there is one; ``None`` is no answer."""
        if not self._pending:
            return
        asked, self._pending = self._pending, set()
        status = await ask_status()
        for server in status["mcpServers"] if status is not None else ():
            if server["name"] in asked:
                self._read_server(server["name"], server["status"], said=server.get("error"))

    def _read_server(self, name: str, status: str, *, said: str | None) -> None:
        if status == _PENDING:
            self._pending.add(name)
        elif status in _FAILED:
            text = f"the engine's MCP server {name} is {status}"
            self._report(ErrorCode.ENGINE_SERVER_FAILED, f"{text}: {said}" if said else text)
