"""What a connect could not load, as its first report and the later questions tell it."""

from __future__ import annotations

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from tai42_agents.claude_code.engine.connect_report import ConnectReport
from tai42_agents.claude_code.engine.error_codes import ErrorCode

from ._asynchronous import asynchronous
from ._claude_sdk_fake import ScriptedClaude


class _Reported:
    def __init__(self) -> None:
        self.errors: list[tuple[ErrorCode, str]] = []
        self.report = ConnectReport(lambda code, text: self.errors.append((code, text)))
        self.claude = ScriptedClaude()

    async def connect(self) -> ClaudeSDKClient:
        client = self.claude.client(ClaudeAgentOptions())
        await client.connect()
        self.report.expect()
        return client

    def status(self, *servers: dict[str, str]) -> None:
        self.claude.answer("mcp_status", {"mcpServers": list(servers)})


def _server(name: str, status: str, **more: str) -> dict[str, str]:
    return {"name": name, "status": status, **more}


@asynchronous
async def test_each_failed_server_and_plugin_is_reported_once() -> None:
    reported = _Reported()
    reported.report.expect()
    servers = [_server("a", "failed"), _server("b", "needs-auth"), _server("c", "connected"), _server("d", "disabled")]
    init = {"mcp_servers": servers, "plugin_errors": [{"plugin": "inline[0]", "type": "x", "message": "no such path"}]}
    reported.report.read(init)
    reported.report.read(init)
    assert reported.errors == [
        (ErrorCode.ENGINE_SERVER_FAILED, "the engine's MCP server a is failed"),
        (ErrorCode.ENGINE_SERVER_FAILED, "the engine's MCP server b is needs-auth"),
        (ErrorCode.PLUGIN_LOAD_FAILED, "the template's plugin inline[0] did not load: no such path"),
    ]


@asynchronous
async def test_a_report_nobody_awaits_or_with_nothing_in_it_reports_nothing() -> None:
    reported = _Reported()
    reported.report.read({"mcp_servers": [_server("a", "failed")]})
    reported.report.expect()
    reported.report.read({})
    assert reported.errors == []


@asynchronous
async def test_a_pending_server_is_asked_for_until_it_settles() -> None:
    reported = _Reported()
    client = await reported.connect()
    reported.report.read({"mcp_servers": [_server("a", "pending"), _server("b", "pending"), _server("c", "pending")]})
    reported.status(
        _server("a", "failed", error="no answer"),
        _server("b", "pending"),
        _server("c", "connected"),
        _server("d", "failed"),
    )
    await reported.report.ask_again(client.get_mcp_status)
    assert reported.errors == [(ErrorCode.ENGINE_SERVER_FAILED, "the engine's MCP server a is failed: no answer")]
    reported.status(_server("b", "needs-auth"))
    await reported.report.ask_again(client.get_mcp_status)
    await reported.report.ask_again(client.get_mcp_status)
    await client.disconnect()
    assert reported.errors[1:] == [(ErrorCode.ENGINE_SERVER_FAILED, "the engine's MCP server b is needs-auth")]
    assert reported.claude.requests == [{"subtype": "mcp_status"}] * 2


@asynchronous
async def test_a_new_connect_forgets_the_servers_of_the_one_before() -> None:
    reported = _Reported()
    client = await reported.connect()
    reported.report.read({"mcp_servers": [_server("a", "pending")]})
    reported.report.expect()
    await reported.report.ask_again(client.get_mcp_status)
    await client.disconnect()
    assert reported.claude.requests == []
