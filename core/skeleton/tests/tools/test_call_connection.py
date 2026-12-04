"""The connection a tool call acts as, resolved at the ``run_tool`` seam on every door and bound for the call.

A tool whose ``tools`` row names a connector receives the acting principal's connection of it through
``call_connection()``, called in process or over the MCP ``tools/call`` edge. The tools of a ``many``
connector's item declare the ``connection`` argument, which chooses the connection and never reaches the
tool; a ``one`` connector's tools declare none and keep every argument of their own. The connection is
the one call's: a nested call of a tool whose item names no connector reads none, and the run's row
records the connection the call used.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastmcp import Client
from pydantic import SecretStr
from tai42_contract.connectors.call import NoCallConnectionError, call_connection
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection
from tai42_contract.connectors.providers import ConfigFieldSpec, ConnectorDescriptor, ConnectorWay, WayCredential

from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding import call_connection as call_connection_module

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")


def _install(cardinality: str) -> None:
    key = ConfigFieldSpec(key="token", label="Token", target="env", secret=True)
    registry.register_connector(
        InstalledConnector(
            item="acme",
            cardinality=cardinality,  # type: ignore[arg-type]
            display_name="Acme",
            connector=ConnectorDescriptor(
                id="acme",
                category="other",
                ways=[ConnectorWay(id="key", label="Key", credential=WayCredential(kind="form", fields=[key]))],
            ),
        )
    )


@pytest.fixture
def resolved(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """Every resolution the seam asks for, ``(connector_id, connection)``; each answers the connection it names."""
    asked: list[tuple[str, str | None]] = []

    async def _resolve(connector_id: str, principal: str | None, connection: str | None = None) -> ResolvedConnection:
        asked.append((connector_id, connection))
        return ResolvedConnection(
            id=connection or "only-one",
            connector_id=connector_id,
            shared=False,
            way="key",
            enabled_sub_services=[],
            expires_at=None,
            credential=ConnectionCredential(fields={"token": SecretStr("t")}),
        )

    monkeypatch.setattr(call_connection_module, "resolve_connection", _resolve)
    # The tools defined below are this module's: its ``tools`` row names the connector ``acme``.
    monkeypatch.setattr(Manifest, "connector_of_module", lambda self, module: "acme" if module == __name__ else None)
    return asked


def _run(cardinality: str, body: Any) -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            registry.reset_registry()
            _install(cardinality)
            try:
                await body()
            finally:
                registry.reset_registry()

    asyncio.run(run())


def test_a_tool_called_in_process_receives_the_resolved_connection(resolved) -> None:
    async def body() -> None:
        @app.tools.tool(force=True)
        async def acme_read() -> str:
            """Read with the call's connection."""
            return call_connection().id

        assert await app._tool_binding.run_tool("acme_read", {}) == "only-one"

    _run("one", body)
    assert resolved == [("acme", None)]


def test_a_tool_called_over_the_mcp_edge_receives_the_resolved_connection(resolved) -> None:
    async def body() -> None:
        @app.tools.tool(force=True)
        async def acme_read() -> str:
            """Read with the call's connection."""
            return call_connection().id

        async with Client(app._fast_mcp) as client:
            result = await client.call_tool("acme_read", {})
        assert result.structured_content == {"result": "only-one"}

    _run("one", body)
    assert resolved == [("acme", None)]


def test_a_many_connectors_tool_declares_connection_and_the_argument_chooses_it(resolved) -> None:
    seen: list[dict[str, Any]] = []

    async def body() -> None:
        @app.tools.tool(force=True)
        async def acme_send(text: str) -> str:
            """Send with the call's connection."""
            seen.append({"text": text})
            return call_connection().id

        tool = (await app.tools.get_tools())["acme_send"]
        assert tool.parameters["properties"]["connection"]["type"] == "string"
        assert "connection" not in tool.parameters.get("required", [])
        async with Client(app._fast_mcp) as client:
            listed = {t.name: t for t in await client.list_tools()}
            assert "connection" in listed["acme_send"].inputSchema["properties"]
            result = await client.call_tool("acme_send", {"text": "hi", "connection": "c-2"})
        assert result.structured_content == {"result": "c-2"}
        assert await app._tool_binding.run_tool("acme_send", {"text": "yo", "connection": "c-3"}) == "c-3"

    _run("many", body)
    assert resolved == [("acme", "c-2"), ("acme", "c-3")]
    assert seen == [{"text": "hi"}, {"text": "yo"}]


def test_a_one_connectors_tool_declares_no_connection_and_keeps_its_own_arguments(resolved) -> None:
    async def body() -> None:
        @app.tools.tool(force=True)
        async def acme_lookup(connection: str) -> str:
            """Look a connection string up; the argument is the tool's own."""
            return f"{connection}@{call_connection().id}"

        assert await app._tool_binding.run_tool("acme_lookup", {"connection": "dsn"}) == "dsn@only-one"

    _run("one", body)
    assert resolved == [("acme", None)]


def test_a_many_connectors_tool_with_an_argument_named_connection_is_refused_at_bind(resolved) -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match="has an argument 'connection' of its own"):

            @app.tools.tool(force=True)
            async def acme_clash(connection: str) -> str:
                """Owns an argument the connector seam declares."""
                return connection

    _run("many", body)


def test_the_run_row_records_the_connection_the_call_used(resolved, run_rows) -> None:
    async def body() -> None:
        @app.tools.tool(force=True)
        async def acme_read() -> str:
            """Read with the call's connection."""
            return call_connection().id

        await app._tool_binding.run_tool("acme_read", {})

    _run("one", body)
    (row,) = run_rows
    assert row.connections == [{"connection_id": "only-one", "shared": False}]


def test_the_run_row_records_the_connection_a_nested_call_used(resolved, run_rows) -> None:
    async def body() -> None:
        @app.tools.tool(force=True)
        async def acme_read() -> str:
            """Read with the call's connection."""
            return call_connection().id

        async def plain_outer() -> str:
            """Call a connector tool from a tool whose item names no connector."""
            return await app._tool_binding.run_tool("acme_read", {})

        plain_outer.__module__ = "elsewhere"
        app.tools.tool(force=True)(plain_outer)
        assert await app._tool_binding.run_tool("plain_outer", {}) == "only-one"

    _run("one", body)
    (row,) = run_rows
    assert row.connections == [{"connection_id": "only-one", "shared": False}]


def test_a_nested_call_of_a_connector_less_tool_reads_no_connection(resolved) -> None:
    async def body() -> None:
        async def plain_read() -> str:
            """Read the call's connection where its item names no connector."""
            try:
                return call_connection().id
            except NoCallConnectionError:
                return "none"

        plain_read.__module__ = "elsewhere"
        app.tools.tool(force=True)(plain_read)

        @app.tools.tool(force=True)
        async def acme_nest() -> list[str]:
            """Call a connector-less tool, then read the call's own connection again."""
            inner = await app._tool_binding.run_tool("plain_read", {})
            return [inner, call_connection().id]

        assert await app._tool_binding.run_tool("acme_nest", {}) == ["none", "only-one"]

    _run("one", body)
