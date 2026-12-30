"""The managed listing's doors, the shared server check's edges and the call seam's bookkeeping.

A network-free listing: ``open_client`` hands back a client whose ``list_tools`` answers by the
bearer the effective config carries, so each request is observable; the kept listings are an
in-memory store.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import mcp.types
import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import ConnectorDescriptor, McpServerDescriptor, SubServiceDescriptor
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

import tai42_skeleton.connectors.managed_listing as listing_mod
import tai42_skeleton.connectors.token_injection as ti
from tai42_skeleton.connectors.command_entry import CommandServerEntry
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime.own_server import own_server_refusal
from tai42_skeleton.connectors.runtime.refresh import ConnectorConnectionError, ConnectorRefreshFailingError
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.connectors.token_injection import ManagedAuth
from tai42_skeleton.tools import mcp_start
from tai42_skeleton.tools.mcp_start import start_listing

from .._fakes.resolved_connection import resolved_connection
from .._textless_errors import textless_errors
from .conftest import CID, form_descriptor, installed, make_oauth_descriptor

URL = "https://acme.test/mcp/mail"
TOOLS = [mcp.types.Tool(name="send", inputSchema={"type": "object"})]
KEPT_TOOLS = [mcp.types.Tool(name="kept", inputSchema={"type": "object"})]


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", URL)
    return httpx.HTTPStatusError(str(status), request=request, response=httpx.Response(status, request=request))


def _entry(*, connector_id: str = "acme", url: str = URL, title: str = "acme_mail") -> TaiMCPConfig:
    return TaiMCPConfig(
        title=title,
        config=MCPConfig(type="http", url=url),
        managed=ConnectorRef(connector_id=connector_id, sub_service="mail"),
    )


def _auth(token: str) -> ManagedAuth:
    return ManagedAuth(connection_id=CID, access_token=token)


def _registered(descriptor: ConnectorDescriptor) -> registry.ConnectorEntry:
    with registry.registrations_fresh():
        registry.register_connector(installed(descriptor))
        return registry.get_connector(descriptor.id)


class _Server:
    """Answers each listing by the bearer it carries: ``answers[bearer]`` is the tools or an exception."""

    def __init__(self, answers: dict[str | None, Any]) -> None:
        self.answers = answers
        self.seen: list[str | None] = []

    def open(self, effective: TaiMCPConfig):
        authorization = (effective.config.headers or {}).get("authorization")
        self.seen.append(authorization)
        answer = self.answers.get(authorization, _status_error(401))

        class _Client:
            async def list_tools(self):
                if isinstance(answer, BaseException):
                    raise answer
                return answer

        @asynccontextmanager
        async def _cm():
            yield _Client()

        return _cm()


async def _run(client: Any) -> list[mcp.types.Tool]:
    return await client.list_tools()


class _Kept:
    """The kept listings as an in-memory store, wired over the listing module's store calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, configured: bool = True) -> None:
        self.rows: dict[str, KeptListing] = {}
        self.writes: list[str] = []

        async def read(title: str) -> KeptListing | None:
            return self.rows.get(title)

        async def keep(title: str, connector_id: str, tools) -> KeptListing:
            self.writes.append(title)
            self.rows[title] = KeptListing(title, connector_id, list(tools), datetime.now(UTC))
            return self.rows[title]

        monkeypatch.setattr(listing_mod, "listing_store_configured", lambda: configured)
        monkeypatch.setattr(listing_mod, "read_kept_listing", read)
        monkeypatch.setattr(listing_mod, "keep_listing", keep)
        _Overlays(monkeypatch)

    def hold(self, title: str, tools: list[mcp.types.Tool]) -> None:
        self.rows[title] = KeptListing(title, "acme", tools, datetime(2026, 1, 1, tzinfo=UTC))


async def _in_an_act(
    config: TaiMCPConfig,
    server: _Server,
    *,
    principal: str | None = "alice",
    prefix: str = "acme_mail",
    outdated: str | None = None,
) -> KeptListing:
    """List ``config`` as an act of ``principal`` does; ``outdated`` is why its answer stands no more."""

    async def why() -> str | None:
        return outdated

    connection = await listing_mod.connection_to_list_with(config, CID, principal)
    return await listing_mod.list_with_connection(config, connection, server.open, _run, prefix=prefix, outdated=why)


class _Resolver:
    """The named-connection resolver the act's listing calls: its calls, and what it answers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
        self.calls: list[tuple[str, str]] = []

        async def resolve(connection_id: str, principal: str) -> ResolvedConnection:
            self.calls.append((connection_id, principal))
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr(listing_mod, "resolve_named_connection", resolve)


def _resolved(token: str) -> ResolvedConnection:
    return resolved_connection(CID, "acme", token=token, enabled_sub_services=["mail"])


@pytest.fixture
def acme() -> None:
    registry.reset_registry()
    registry.register_connector(installed(make_oauth_descriptor()))


# -- the mounted server -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sub_services", "titles", "prefixes"),
    [
        (["mail"], ["acme_1"], ["acme"]),
        (["mail", "files"], ["acme_1_mail", "acme_1_files"], ["acme_mail", "acme_files"]),
    ],
    ids=["one", "several"],
)
def test_a_server_carries_its_sub_service_only_where_the_connector_has_several(sub_services, titles, prefixes):
    descriptor = form_descriptor("acme_1", *sub_services)
    entry = replace(_registered(descriptor), name="acme")
    servers = [listing_mod.mounted_server(entry, sub, None, None) for sub in sub_services]
    assert [server.title for server in servers] == titles
    assert [listing_mod.mounted_title(descriptor, sub) for sub in sub_services] == titles
    assert [server.prefix for server in servers] == prefixes
    assert [server.ref for server in servers] == [
        ConnectorRef(connector_id="acme_1", sub_service=sub) for sub in sub_services
    ]


def test_a_mounted_servers_entry_names_its_tools_as_served():
    settings = MountedServerSettings(
        connector_id="acme_1",
        sub_service="mail",
        include=["Send"],
        exclude=["list-all"],
        extensions={"Send": [["chain"]]},
    )
    descriptor = form_descriptor("acme_1", "mail")
    server = listing_mod.mounted_server(replace(_registered(descriptor), name="acme"), "mail", settings, None)
    config = server.config
    assert config.title == "acme_1"
    assert config.managed == server.ref
    assert config.include == ["acme__send"]
    assert config.exclude == ["acme__list_all"]
    assert config.extensions == {"acme__send": [["chain"]]}
    assert (config.config.url, config.config.headers or {}) == (server.launch.url, server.launch.extra_headers)


@pytest.mark.parametrize("own", [{}, {"call_timeout_seconds": 600.0, "probe_timeout_seconds": 60.0}])
def test_a_mounted_servers_entry_carries_the_servers_own_values(own: dict[str, Any]):
    settings = MountedServerSettings(connector_id="acme", sub_service="mail", **own, schema_max_depth=80)
    remote = listing_mod.mounted_server(_registered(form_descriptor("acme", "mail")), "mail", settings, None)
    command = replace(remote, launch=McpServerDescriptor(type="sandbox", command="acme-mcp"))
    assert isinstance(command.config, CommandServerEntry)
    for config in (remote.config, command.config):
        assert config.call_timeout_seconds == own.get("call_timeout_seconds")
        assert config.probe_timeout_seconds == own.get("probe_timeout_seconds")
        assert config.schema_max_depth == 80


def test_two_reads_of_an_unchanged_server_are_equal_and_a_changed_listing_is_not():
    entry = _registered(form_descriptor("acme", "mail"))

    def read(tools: list[mcp.types.Tool], day: int) -> listing_mod.MountedServer:
        kept = KeptListing("acme", "acme", [tool.model_copy() for tool in tools], datetime(2026, 1, day, tzinfo=UTC))
        return listing_mod.mounted_server(entry, "mail", None, kept)

    assert read(TOOLS, 1) == read(TOOLS, 2)
    assert read(TOOLS, 1) != read(KEPT_TOOLS, 1)
    assert read(TOOLS, 1) != listing_mod.mounted_server(entry, "mail", None, None)


# -- the listing outside a connection's act -----------------------------------------------------------


async def test_a_kept_listing_binds_with_no_request(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme_mail", ask_server=False) == KEPT_TOOLS
    assert server.seen == []


async def test_with_none_kept_the_answer_with_no_credential_is_kept(monkeypatch):
    kept = _Kept(monkeypatch)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme_mail", ask_server=False) == TOOLS
    assert server.seen == [None]
    assert kept.rows["acme_mail"].tools == TOOLS


@pytest.mark.parametrize("status", [401, 403])
async def test_with_none_kept_a_refusal_records_the_needs_a_connection_text(monkeypatch, status):
    kept = _Kept(monkeypatch)
    server = _Server({None: _status_error(status)})
    with pytest.raises(listing_mod.ManagedEntryNeedsConnectionError) as caught:
        await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme_mail", ask_server=False)
    assert str(caught.value) == (
        "acme_mail needs a connection of connector acme: its tools are listed inside a connect, a reconnect or "
        "a sub-services act of it"
    )
    assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)
    assert kept.writes == []


async def test_with_none_kept_another_failure_is_raised_as_it_is(monkeypatch):
    _Kept(monkeypatch)
    server = _Server({None: _status_error(500)})
    with pytest.raises(httpx.HTTPStatusError):
        await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme_mail", ask_server=False)


async def test_asking_the_server_replaces_the_kept_listing_with_its_answer(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme_mail", ask_server=True) == TOOLS
    assert server.seen == [None]
    assert kept.rows["acme_mail"].tools == TOOLS


@pytest.mark.parametrize("status", [401, 500])
async def test_asking_the_server_leaves_a_kept_listing_bound_on_any_failure(monkeypatch, caplog, status):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: _status_error(status)})
    with caplog.at_level(logging.WARNING, logger=listing_mod.__name__):
        assert (
            await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme_mail", ask_server=True) == KEPT_TOOLS
        )
    assert kept.writes == []
    assert "its listing kept at 2026-01-01T00:00:00+00:00 stays bound" in caplog.text


def _hanging(asked: asyncio.Event) -> listing_mod.ListTools:
    async def run(_client: Any) -> list[mcp.types.Tool]:
        asked.set()
        return await asyncio.Future()

    return run


async def _start(run: listing_mod.ListTools, *, lifetime: float) -> list[mcp.types.Tool]:
    return await start_listing(
        lambda: listing_mod.list_entry(_entry(), _Server({None: TOOLS}).open, run, prefix="acme_mail", ask_server=True),
        title="acme_mail",
        key="acme_mail",
        wait=None,
        lifetime=lifetime,
        on_late_outcome=lambda _start, _outcome: None,
    )


async def test_a_server_that_hangs_past_the_start_budget_leaves_the_kept_listing_bound(monkeypatch, caplog):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    with caplog.at_level(logging.WARNING, logger=listing_mod.__name__):
        assert await _start(_hanging(asyncio.Event()), lifetime=0.05) == KEPT_TOOLS
    assert kept.writes == []
    assert "did not start within the start budget 0.05s" in caplog.text


async def test_a_server_that_hangs_with_no_listing_kept_fails_on_the_start_budget(monkeypatch):
    _Kept(monkeypatch)
    with pytest.raises(TimeoutError, match="did not start within the start budget"):
        await _start(_hanging(asyncio.Event()), lifetime=0.05)


async def test_a_start_cancelled_within_its_budget_answers_no_kept_listing(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    asked = asyncio.Event()
    start = asyncio.create_task(_start(_hanging(asked), lifetime=WAIT_TIMEOUT_S))
    await park_until(asked)
    await mcp_start.aclose()
    with pytest.raises(RuntimeError, match="start cancelled before it completed"):
        await start


async def test_an_entry_that_is_not_managed_is_asked_as_it_is_and_kept_nowhere(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("hand", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    hand = TaiMCPConfig(title="hand", config=MCPConfig(type="http", url=URL))
    assert await listing_mod.list_entry(hand, server.open, _run, prefix="acme_mail", ask_server=False) == TOOLS
    assert kept.writes == []


async def test_with_no_store_nothing_is_read_or_kept(monkeypatch):
    kept = _Kept(monkeypatch, configured=False)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme_mail", ask_server=False) == TOOLS
    assert kept.writes == []


# -- the listing inside a connection's act ------------------------------------------------------------


@pytest.mark.usefixtures("acme")
async def test_the_act_lists_with_the_named_connection_as_its_principal_and_keeps_the_answer(monkeypatch, caplog):
    kept = _Kept(monkeypatch)
    resolver = _Resolver(monkeypatch, _resolved("the-token"))
    server = _Server({"Bearer the-token": TOOLS})
    with caplog.at_level(logging.INFO, logger=listing_mod.__name__):
        result = await _in_an_act(_entry(), server)
    assert result.tools == TOOLS
    assert resolver.calls == [(CID, "alice")]
    assert server.seen == ["Bearer the-token"]
    assert kept.rows["acme_mail"].tools == TOOLS
    assert f"connectors: managed entry 'acme_mail' listed with connection {CID}: 1 tools kept" in caplog.text


@pytest.mark.usefixtures("acme")
@pytest.mark.parametrize(
    ("principal", "resolved", "answer", "cause"),
    [
        (None, _resolved("t"), TOOLS, ConnectionRefusedByResolverError),
        (
            "alice",
            ConnectionRefusedByResolverError("connection c is not yours"),
            TOOLS,
            ConnectionRefusedByResolverError,
        ),
        ("alice", _resolved("t"), _status_error(401), httpx.HTTPStatusError),
    ],
    ids=["no principal", "connection refused", "credential refused"],
)
async def test_a_failed_act_listing_names_the_entry_and_the_connection(monkeypatch, principal, resolved, answer, cause):
    kept = _Kept(monkeypatch)
    _Resolver(monkeypatch, resolved)
    server = _Server({"Bearer t": answer})
    with pytest.raises(listing_mod.ActListingFailedError) as caught:
        await _in_an_act(_entry(), server, principal=principal)
    assert str(caught.value).startswith(f"acme_mail: the listing with connection {CID} failed: ")
    assert isinstance(caught.value.__cause__, cause)
    assert kept.writes == []


@pytest.mark.usefixtures("acme")
@textless_errors
async def test_a_failed_act_listing_whose_failure_gives_no_text_names_its_type(monkeypatch, error):
    _Kept(monkeypatch)
    _Resolver(monkeypatch, _resolved("t"))
    with pytest.raises(listing_mod.ActListingFailedError) as caught:
        await _in_an_act(_entry(), _Server({"Bearer t": error}))
    assert str(caught.value) == f"acme_mail: the listing with connection {CID} failed: {type(error).__name__}"


@pytest.mark.usefixtures("acme")
async def test_an_acts_answer_that_stands_no_more_is_not_kept(monkeypatch):
    kept = _Kept(monkeypatch)
    _Resolver(monkeypatch, _resolved("t"))
    with pytest.raises(listing_mod.ActListingFailedError) as caught:
        await _in_an_act(_entry(), _Server({"Bearer t": TOOLS}), outdated="it changed")
    assert str(caught.value) == f"acme_mail: the listing with connection {CID} was not kept: it changed"
    assert kept.writes == []


# -- the overlay rows of a tool the new listing lacks ----------------------------------------------


class _Overlays:
    """The catalog's overlay rows: the names deleted, each delete failing on ``error``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> None:
        self.deleted: list[str] = []
        self.error = error
        monkeypatch.setattr(listing_mod, "tool_meta_store", lambda: self)

    async def delete_meta(self, tool_name: str) -> None:
        if self.error is not None:
            raise self.error
        self.deleted.append(tool_name)


def _tools(*names: str) -> list[mcp.types.Tool]:
    return [mcp.types.Tool(name=name, inputSchema={"type": "object"}) for name in names]


def _extended_entry() -> TaiMCPConfig:
    return _entry().model_copy(update={"extensions": {"acme__list_all": [["chain", "log"]], "acme__send": [["chain"]]}})


@pytest.mark.usefixtures("acme")
@pytest.mark.parametrize("door", ["the reload", "the act"])
async def test_a_listing_drops_the_overlay_rows_of_each_tool_it_lacks_and_of_its_branches(monkeypatch, door):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", _tools("send", "List-All"))
    overlays = _Overlays(monkeypatch)
    _Resolver(monkeypatch, _resolved("t"))
    server = _Server({None: _tools("send", "read"), "Bearer t": _tools("send", "read")})
    if door == "the act":
        await _in_an_act(_extended_entry(), server, prefix="acme")
    else:
        await listing_mod.list_entry(_extended_entry(), server.open, _run, prefix="acme", ask_server=True)
    assert overlays.deleted == ["acme__list_all", "acme__list_all_chain", "acme__list_all_chain_log"]
    assert [tool.name for tool in kept.rows["acme_mail"].tools] == ["send", "read"]


async def test_a_listing_whose_overlay_rows_cannot_be_dropped_leaves_the_kept_one_so_the_next_drops_them(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", _tools("gone"))
    _Overlays(monkeypatch, RuntimeError("the store is down"))
    server = _Server({None: TOOLS})
    with pytest.raises(RuntimeError, match="the store is down"):
        await listing_mod.list_entry(_entry(), server.open, _run, prefix="acme", ask_server=True)
    assert [tool.name for tool in kept.rows["acme_mail"].tools] == ["gone"]


# -- the shared server check -----------------------------------------------------------------------


_LOOKALIKE_REFUSAL = (
    "MCP entry 'acme_mail_home' carries the reference of connector acme but its url is not the one connector "
    "'acme' defines for sub-service 'mail', so no credential is sent to it; "
    "remove the reference from this entry"
)


class _ClosingPool:
    """A pool that refuses to open anything."""

    @asynccontextmanager
    async def current(self, *, config: dict[str, Any]):
        raise AssertionError("a refused entry opens no session")
        yield


async def _door_call(config: TaiMCPConfig) -> None:
    async def run(client, meta):
        return await client.call_tool_mcp("send", {}, meta=meta)

    await ti.with_managed_auth(config, "http", _ClosingPool(), run, tool_name="send")  # type: ignore[arg-type]


async def _door_forced_refresh(config: TaiMCPConfig) -> None:
    await ti._force_refresh(config, _auth("kept"), "secret")


async def _door_act_listing(config: TaiMCPConfig) -> None:
    with pytest.raises(listing_mod.ActListingFailedError) as caught:
        await _in_an_act(config, _Server({}))
    assert isinstance(caught.value.__cause__, ConnectorConnectionError)


@pytest.mark.usefixtures("acme")
@pytest.mark.parametrize(
    ("door", "raises"),
    [
        (_door_call, True),
        (_door_forced_refresh, True),
        (_door_act_listing, False),
    ],
    ids=["call seam", "forced refresh", "act listing"],
)
async def test_every_door_gives_the_one_refusal_and_resolves_nothing(monkeypatch, caplog, door, raises):
    calls: list[str] = []

    async def resolve(*_args, **_kwargs):
        calls.append("resolve")

    monkeypatch.setattr(ti, "_resolve_for_config", resolve)
    monkeypatch.setattr(listing_mod, "resolve_named_connection", resolve)
    _Kept(monkeypatch)
    lookalike = _entry(url="https://elsewhere.test/mcp", title="acme_mail_home")
    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.connectors.token_injection"):
        if raises:
            with pytest.raises(ConnectorConnectionError) as caught:
                await door(lookalike)
            assert str(caught.value) == _LOOKALIKE_REFUSAL
        else:
            await door(lookalike)
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
        f"connectors: {_LOOKALIKE_REFUSAL}"
    ]
    assert calls == []


def test_a_descriptor_whose_server_is_not_http_refuses_an_http_entry():
    descriptor = make_oauth_descriptor()
    descriptor.sub_services["mail"] = SubServiceDescriptor(
        id="mail", display_name="Mail", scopes=["mail.read"], mcp_server=McpServerDescriptor(type="stdio", command="x")
    )
    assert own_server_refusal(_entry(), descriptor) == "connector 'acme' defines no http server for sub-service 'mail'"


def test_a_stdio_entry_is_never_refused():
    stdio = TaiMCPConfig(
        title="acme_mail",
        config=MCPConfig(type="stdio", command="uvx", args=["acme-mcp==1"]),
        managed=ConnectorRef(connector_id="acme", sub_service="mail"),
    )
    assert own_server_refusal(stdio, None) is None


def test_the_check_refuses_to_judge_an_entry_that_is_not_managed():
    with pytest.raises(RuntimeError, match="not connector-managed"):
        own_server_refusal(TaiMCPConfig(title="hand", config=MCPConfig(type="http", url=URL)), None)


# -- the call seam's bookkeeping -------------------------------------------------------------------


def test_a_failing_refresh_becomes_the_refresh_failing_result():
    result = ti.managed_auth_error_result(ConnectorRefreshFailingError("budget spent", connection_id=CID))
    payload = ti.extract_connector_error_payload(result)
    assert payload is not None
    assert payload["code"] == "refresh_failing"
    assert payload["connection_id"] == CID


async def test_a_failing_close_of_a_session_is_logged_and_never_replaces_the_calls_outcome(caplog):
    class _Pool:
        async def close_where(self, match):
            raise RuntimeError("socket not closed")

    with caplog.at_level(logging.INFO, logger="tai42_skeleton.connectors.token_injection"):
        await ti._close_sessions(_Pool(), {}, "under test")  # type: ignore[arg-type]
    [record] = [r for r in caplog.records if "pooled MCP session" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert record.exc_info is not None
