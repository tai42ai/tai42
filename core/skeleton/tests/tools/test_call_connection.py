"""The connection a tool call acts as, resolved at the ``run_tool`` seam on every door and bound for the call.

A tool whose ``tools`` row names a connector receives the acting principal's connection of it through
``call_connection()``, called in process or over the MCP ``tools/call`` edge. The tools of a ``many``
connector's item declare the ``connection`` argument, which chooses the connection and never reaches the
tool; a ``one`` connector's tools declare none and keep every argument of their own. The connection is
the one call's: a nested call of a tool whose item names no connector reads none, and the run's row
records the connection the call used.

A tool of a connector's mounted server, or of a manifest entry with ``managed``, is called the same way: whatever
wraps the call reads the connection the server is sent, and the ``connection`` argument, never sent to the
server, stays in the call for whoever runs the tool again.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import mcp.types
import pytest
from fastmcp import Client
from tai42_contract.connectors.call import NoCallConnectionError, call_connection
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorCardinality,
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    WayCredential,
)
from tai42_contract.extensions import ExtensionKind
from tai42_contract.manifest import MCPConfig, TaiMCPConfig

from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.managed_listing import MountedServer
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime.resolver import SeveralConnectionsHeldError
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding import call_connection as call_connection_module

from .._fakes.mcp_surface import clean_server
from .._fakes.remote_mcp_tool import tool_result
from .._fakes.resolved_connection import resolved_connection

pytestmark = pytest.mark.usefixtures(
    clean_server.__name__, "preset_use_admitted", "preset_manager_restored", "door_context", "as_the_platform"
)


def _install(cardinality: ConnectorCardinality) -> None:
    key = ConfigFieldSpec(key="token", label="Token", target="env", secret=True)
    registry.register_connector(
        InstalledConnector(
            item="acme",
            plugin="acme",
            display_name="Acme",
            connector=ConnectorDescriptor(
                id="acme",
                cardinality=cardinality,
                category="other",
                ways=[ConnectorWay(id="key", label="Key", credential=WayCredential(kind="form", fields=[key]))],
            ),
        )
    )


@pytest.fixture
def resolved(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """Every resolution the seam asks for, ``(connector_id, connection)``; each answers the connection it names."""
    asked: list[tuple[str, str | None]] = []

    async def _resolve(
        connector_id: str, principal: str | None, connection: str | None = None, **_admitted: Any
    ) -> ResolvedConnection:
        asked.append((connector_id, connection))
        return resolved_connection(connection or "only-one", connector_id, fields={"token": "t"})

    monkeypatch.setattr(call_connection_module, "resolve_connection", _resolve)
    # The tools defined below are this module's: its ``tools`` row names the connector ``acme``.
    monkeypatch.setattr(Manifest, "connector_of_module", lambda self, module: "acme" if module == __name__ else None)
    return asked


def _run(cardinality: ConnectorCardinality, body: Any) -> None:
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


# -- a server's tools ---------------------------------------------------------

_SERVER = "acme"
_URL = "https://acme.test/mcp"
_TOOL = "acme__send"


class _Server:
    """A ``FastMCPClient`` stand-in recording the arguments and the credential of every call it is sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[dict[str, Any], str | None]] = []

    def current(self, *, config: dict[str, Any]) -> Any:
        credential = (config["config"]["headers"] or {}).get("authorization")

        class _Session:
            @staticmethod
            async def call_tool_mcp(name: str, arguments: dict[str, Any], meta: Any = None, timeout: Any = None) -> Any:
                self.sent.append((arguments, credential))
                return tool_result('{"done": true}')

        @asynccontextmanager
        async def session() -> AsyncIterator[_Session]:
            yield _Session()

        return session()


class _Held:
    """The connections the caller holds, as the resolver serves them; each one's token is its id."""

    def __init__(self, *connections: str) -> None:
        self.connections = list(connections)
        self.asked: list[str | None] = []

    async def resolve(
        self, connector_id: str, principal: str | None, connection: str | None = None, **_admitted: Any
    ) -> Any:
        self.asked.append(connection)
        if connection is None and len(self.connections) > 1:
            raise SeveralConnectionsHeldError("name one in connection")
        chosen = connection or self.connections[0]
        if chosen not in self.connections:
            raise ConnectionRefusedByResolverError(f"connection {chosen} is not yours")
        return resolved_connection(chosen, connector_id, token=chosen)


def _bound_connection() -> str | None:
    try:
        return call_connection().id
    except NoCallConnectionError:
        return None


def _extensions(read: list[str | None]) -> dict[str, tuple[Callable[..., Any], ExtensionKind]]:
    """Three extensions, each noting in ``read`` the connection its own call reads.

    ``noting`` calls the tool it wraps, ``again`` runs it by its name on its own arguments, and ``each`` by its name
    once per item, taking no argument of the tool's own.
    """

    def noting(func: Callable[..., Any], name: str, desc: str) -> Callable[..., Any]:
        async def branch(**arguments: Any) -> Any:
            read.append(_bound_connection())
            return await func(**arguments)

        return _presenting(branch, inspect.signature(func), func)

    def again(func: Callable[..., Any], name: str, desc: str) -> Callable[..., Any]:
        async def branch(**arguments: Any) -> Any:
            read.append(_bound_connection())
            return await app.tools.run_tool(name, arguments)

        return _presenting(branch, inspect.signature(func).replace(return_annotation=Any), func)

    def each(func: Callable[..., Any], name: str, desc: str) -> Callable[..., Any]:
        async def branch(items: list[dict[str, Any]]) -> list[Any]:
            read.append(_bound_connection())
            return [await app.tools.run_tool(name, item) for item in items]

        return _presenting(branch, inspect.signature(branch, eval_str=True), func)

    return {
        "noting": (noting, ExtensionKind.WRAPPER),
        "again": (again, ExtensionKind.TRANSFORMER),
        "each": (each, ExtensionKind.TRANSFORMER),
    }


def _presenting(branch: Any, signature: inspect.Signature, func: Callable[..., Any]) -> Callable[..., Any]:
    branch.__signature__ = signature
    branch.__annotations__ = {name: param.annotation for name, param in signature.parameters.items()}
    branch.__annotations__["return"] = signature.return_annotation
    branch.__module__ = func.__module__
    return branch


def _mount(managed: ConnectorRef) -> TaiMCPConfig:
    server = MountedServer(
        title=_SERVER,
        connector=registry.get_connector(managed.connector_id),
        prefix=_SERVER,
        ref=managed,
        launch=McpServerDescriptor(type="http", url=_URL),
        settings=MountedServerSettings(connector_id=managed.connector_id, sub_service=managed.sub_service),
        kept_tools=None,
    )
    app._mounted_servers[server.title] = server
    manifest = app._tool_binding._require_manifest()
    manifest.include_title_mcp_tools_map[server.title] = frozenset()
    manifest.exclude_title_mcp_tools_map[server.title] = frozenset()
    return server.config


def _enter(managed: ConnectorRef | None) -> TaiMCPConfig:
    entry = TaiMCPConfig(title=_SERVER, config=MCPConfig(type="http", url=_URL), managed=managed)
    app._tool_binding._require_manifest().replace_mcp([entry])
    return entry


type _Serve = Callable[[ConnectorRef], TaiMCPConfig]


@pytest.fixture(params=[_mount, _enter], ids=["mounted", "manifest-entry"])
def serve(request: pytest.FixtureRequest) -> _Serve:
    """How the server comes to be served: a connector's mounted server, or a manifest entry with ``managed``."""
    return request.param


def _over_a_server(
    monkeypatch: pytest.MonkeyPatch,
    held: _Held,
    config: Callable[[], TaiMCPConfig],
    body: Callable[[], Awaitable[None]],
    *,
    cardinality: ConnectorCardinality = "many",
) -> tuple[list[tuple[dict[str, Any], str | None]], list[str | None]]:
    """Run ``body`` with the server's tool bound beside a branch of it per extension.

    Returns what the server was sent and the connections the branches' own calls read.
    """
    server, read = _Server(), []
    monkeypatch.setattr(call_connection_module, "resolve_connection", held.resolve)
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "additionalProperties": False}
    listed = mcp.types.Tool(name="send", description="Send.", inputSchema=schema)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            registry.reset_registry()
            _install(cardinality)
            try:
                combos = []
                for name, (extension, kind) in _extensions(read).items():
                    app.extensions.extension(extension, kind=kind, name=name)
                    combos.append([name])
                app._tool_binding.register_tool_info(_TOOL, combos)
                app._tool_binding.mcp_tools(config(), [listed])
                with patch("tai42_skeleton.tools.adapters.mcp_tool_to_func.FastMCPClient", return_value=server):
                    await body()
            finally:
                registry.reset_registry()

    asyncio.run(run())
    return server.sent, read


_ACME = ConnectorRef(connector_id="acme")


def test_what_wraps_a_servers_tool_reads_the_connection_the_server_is_sent(
    monkeypatch: pytest.MonkeyPatch, serve: _Serve, run_rows: list[Any]
) -> None:
    held = _Held("mine")

    async def body() -> None:
        await app.tools.run_tool(f"{_TOOL}_noting", {"text": "hi"})

    sent, read = _over_a_server(monkeypatch, held, lambda: serve(_ACME), body, cardinality="one")
    assert (sent, read, held.asked) == ([({"text": "hi"}, "Bearer mine")], ["mine"], [None])
    assert [row.connections for row in run_rows] == [[{"connection_id": "mine", "shared": False}]]


def test_the_named_connection_stays_in_the_call_of_whoever_runs_the_tool_again(
    monkeypatch: pytest.MonkeyPatch, serve: _Serve
) -> None:
    held = _Held("c-1", "c-2")

    async def body() -> None:
        await app.tools.run_tool(_TOOL, {"text": "a", "connection": "c-1"})
        await app.tools.run_tool(f"{_TOOL}_again", {"text": "b", "connection": "c-2"})

    sent, read = _over_a_server(monkeypatch, held, lambda: serve(_ACME), body)
    assert sent == [({"text": "a"}, "Bearer c-1"), ({"text": "b"}, "Bearer c-2")]
    assert read == ["c-2"]
    assert held.asked == ["c-1", "c-2", "c-2"]


@pytest.mark.parametrize(("connections", "bound"), [(("c-1",), "c-1"), (("c-1", "c-2"), None)], ids=["one", "several"])
def test_a_branch_that_takes_no_connection_acts_by_the_only_one_and_each_call_it_makes_by_its_own(
    monkeypatch: pytest.MonkeyPatch, serve: _Serve, connections: tuple[str, ...], bound: str | None
) -> None:
    async def body() -> None:
        items = [{"text": connection, "connection": connection} for connection in connections]
        await app.tools.run_tool(f"{_TOOL}_each", {"items": items})

    sent, read = _over_a_server(monkeypatch, _Held(*connections), lambda: serve(_ACME), body)
    assert sent == [({"text": connection}, f"Bearer {connection}") for connection in connections]
    assert read == [bound]


def test_a_call_naming_none_of_several_connections_is_refused_and_reaches_no_server(
    monkeypatch: pytest.MonkeyPatch, serve: _Serve
) -> None:
    async def body() -> None:
        for arguments in ({"text": "hi"}, {"text": "hi", "connection": "c-9"}):
            with pytest.raises(ConnectionRefusedByResolverError, match=r"name one in connection|c-9 is not yours"):
                await app.tools.run_tool(_TOOL, arguments)
        with pytest.raises(ConnectionRefusedByResolverError, match="name one in connection"):
            await app.tools.run_tool(f"{_TOOL}_each", {"items": [{"text": "hi"}]})

    sent, read = _over_a_server(monkeypatch, _Held("c-1", "c-2"), lambda: serve(_ACME), body)
    assert (sent, read) == ([], [None])


def test_a_preset_over_a_servers_tool_runs_on_the_connection_it_fixes_or_its_caller_names(
    monkeypatch: pytest.MonkeyPatch, serve: _Serve
) -> None:
    held = _Held("c-1", "c-2")

    async def body() -> None:
        app.extensions.extension(_plain, kind=ExtensionKind.WRAPPER, name="plain")
        await app.preset_manager.register("fixing", _TOOL, {"connection": "c-1"}, [["plain"]], "d")
        await app.preset_manager.register("passing", _TOOL, {"text": "p"}, [["plain"]], "d")
        for name in ("fixing", "fixing_plain"):
            await app.tools.run_tool(name, {"text": name})
        for name in ("passing", "passing_plain"):
            await app.tools.run_tool(name, {"connection": "c-2"})

    sent, _ = _over_a_server(monkeypatch, held, lambda: serve(_ACME), body)
    assert sent == [
        ({"text": "fixing"}, "Bearer c-1"),
        ({"text": "fixing_plain"}, "Bearer c-1"),
        ({"text": "p"}, "Bearer c-2"),
        ({"text": "p"}, "Bearer c-2"),
    ]
    assert held.asked == ["c-1", "c-1", "c-2", "c-2"]


def _plain(func: Callable[..., Any], name: str, desc: str) -> Callable[..., Any]:
    async def branch(**arguments: Any) -> Any:
        return await func(**arguments)

    return _presenting(branch, inspect.signature(func), func)


def test_a_tool_of_an_entry_that_uses_no_connector_is_called_with_no_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _Held("mine")

    async def body() -> None:
        await app.tools.run_tool(f"{_TOOL}_noting", {"text": "hi"})

    sent, read = _over_a_server(monkeypatch, held, lambda: _enter(None), body)
    assert (sent, read, held.asked) == ([({"text": "hi"}, None)], [None], [])
