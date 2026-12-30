"""Failed-MCP recording/listing, the missing-tools ignore set, live MCP status, and
the ``_load_mcps`` probe seam (early return, budgets, pooled client)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock

import httpx
import mcp.types
import pytest
from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import lifecycle as lifecycle_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.lifecycle import mcp_probe as mcp_probe_module
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.connectors import managed_listing as listing_module
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.mcp_start import McpStartPending, StartId

from ...connectors import mcp_fakes
from ...connectors.credential_path import (
    CONNECTION_ID,
    bind_as_serving,
    on_loop,
    owner_loop,
)
from ._credential_app import BUDGET
from ._doubles import _cfg, _failed_row, _FakeMcpTool, _Mixin, _mixin
from ._stdio_servers import end_every_bounded_connect


class _Resp:
    """A minimal stand-in for an ``httpx`` response carrying a status."""

    def __init__(self, status: int) -> None:
        self.status_code = status


class _HttpError(Exception):
    """A probe error carrying an HTTP status the way an ``httpx`` response error does."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.response = _Resp(status)


def test_record_failed_mcp_records_credential_free_detail():
    m = _Mixin()
    m._record_failed_mcp(
        _cfg("gh"),
        _HttpError("Client error '401 Unauthorized' for url 'https://user:p4ss@h/sse?apikey=leakval'", 401),
    )
    row = m._failed_mcps["gh"]
    assert row["status"] == "unavailable"
    assert row["category"] == "auth"  # a 401 reads as auth, never an outage
    assert row["http_status"] == 401
    # The URL userinfo and query values are redacted — no credential rides the record.
    assert "p4ss" not in row["message"]
    assert "leakval" not in row["message"]
    assert "https://***@h/sse?apikey=***" in row["message"]
    # The list door surfaces the same record under a ``title`` key, nothing more.
    assert m._list_failed_mcps() == [{"title": "gh", **row}]


def test_a_starting_record_keeps_its_start_and_the_list_and_status_doors_leave_it_out():
    m = _Mixin()
    start = StartId()
    m._record_failed_mcp(_cfg("gh"), McpStartPending("gh", 3.0, 15.0, start=start))
    assert m._failed_mcps["gh"]["start"] is start
    [row] = m._list_failed_mcps()
    assert row["title"] == "gh"
    assert row["category"] == "starting"
    assert "start" not in row
    assert m._live_mcp_status()["failed"] == [row]


def test_failed_mcp_categories_cover_auth_unreachable_error():
    m = _Mixin()
    m._record_failed_mcp(_cfg("a"), _HttpError("forbidden", 403))
    m._record_failed_mcp(_cfg("b"), TimeoutError("slow"))
    m._record_failed_mcp(_cfg("c"), httpx.ConnectError("no route to host"))
    m._record_failed_mcp(_cfg("d"), _HttpError("server error", 500))
    m._record_failed_mcp(_cfg("e"), RuntimeError("something odd"))
    categories = {title: m._failed_mcps[title]["category"] for title in ("a", "b", "c", "d", "e")}
    assert categories == {"a": "auth", "b": "unreachable", "c": "unreachable", "d": "error", "e": "error"}
    assert m._failed_mcps["b"]["http_status"] is None
    assert m._failed_mcps["d"]["http_status"] == 500


def test_record_failed_mcp_reads_status_through_a_wrapped_cause():
    # A probe error is often a client error wrapping an httpx response error; the
    # status and category are read across the cause chain, not just the outermost.
    m = _Mixin()
    try:
        try:
            raise _HttpError("Unauthorized", 401)
        except _HttpError as inner:
            raise RuntimeError("probe handshake failed") from inner
    except RuntimeError as wrapped:
        m._record_failed_mcp(_cfg("wrapped"), wrapped)
    assert m._failed_mcps["wrapped"]["category"] == "auth"
    assert m._failed_mcps["wrapped"]["http_status"] == 401


def test_record_failed_mcp_reads_an_exception_groups_members():
    # A failed close of several pooled sessions raises them together as one group; the record reads
    # each member's status, category and text.
    m = _Mixin()
    m._record_failed_mcp(
        _cfg("grouped"),
        ExceptionGroup("Errors closing pooled FastMCPClient clients", [_HttpError("unauthorized", 401)]),
    )
    row = m._failed_mcps["grouped"]
    assert (row["category"], row["http_status"]) == ("auth", 401)
    assert "unauthorized" in row["message"]
    m._record_failed_mcp(
        _cfg("two"),
        ExceptionGroup(
            "Errors closing pooled FastMCPClient clients",
            [RuntimeError("stale session"), httpx.ConnectError("no route to host")],
        ),
    )
    row = m._failed_mcps["two"]
    assert row["category"] == "unreachable"
    assert row["message"] == "Errors closing pooled FastMCPClient clients: stale session; no route to host"


def test_missing_tools_ignore_maps_failed_titles_to_tool_names():
    m = _Mixin()
    m._failed_mcps = {"svc": _failed_row()}

    class _M:
        include_title_mcp_tools_map: ClassVar[dict[str, set[str]]] = {"svc": {"svc__a", "svc__b"}}

    # _missing_tools_ignore only reads include_title_mcp_tools_map; the pydantic
    # Manifest cannot be structurally matched by this minimal stand-in.
    m._manifest = cast("Manifest", _M())
    assert m._missing_tools_ignore() == frozenset({"svc__a", "svc__b"})


class _UnusableIncludeManifest:
    """A stand-in carrying the two maps ``_missing_tools_ignore`` reads."""

    def __init__(self, module_tools: set[str]) -> None:
        self.include_title_mcp_tools_map = {"svc": {"svc__good", "svc__broken"}}
        self.include_module_tools_map = {"mod": module_tools}


def test_missing_tools_ignore_holds_an_included_tool_skipped_for_an_unusable_schema():
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc__good"}}
    m._mcp_skipped_tools = {"svc": {"svc__broken": "unusable_schema"}}
    m._manifest = cast("Manifest", _UnusableIncludeManifest(module_tools=set()))

    assert m._missing_tools_ignore() == frozenset({"svc__broken"})


def test_missing_tools_ignore_checks_an_unusable_schema_name_a_tools_entry_also_includes():
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc__good"}}
    m._mcp_skipped_tools = {"svc": {"svc__broken": "unusable_schema"}}
    m._manifest = cast("Manifest", _UnusableIncludeManifest(module_tools={"svc__broken"}))

    assert m._missing_tools_ignore() == frozenset()


@pytest.mark.parametrize(
    ("down", "tools", "excused"),
    [
        ({"extensions": {"svc__a": [["loud"]]}}, [], {"svc__a"}),
        ({}, [{"include": ["local"], "extensions": {"svc__a": [["loud"]]}}], {"svc__a"}),
        ({"exclude": ["svc__a"], "extensions": {"svc__a": [["loud"]]}}, [], set()),
        ({"include": ["svc__b"], "extensions": {"svc__a": [["loud"]]}}, [], {"svc__b"}),
        ({"extensions": {"local": [["loud"]]}}, [], set()),
        ({"extensions": {"svc__a": [["loud"]]}}, [{"include": ["svc__a"]}], set()),
    ],
    ids=["its-own", "extended-by-another-entry", "excluded", "not-in-include", "another-name", "a-tools-entry-s-own"],
)
def test_missing_tools_ignore_holds_the_extended_tools_a_failed_server_was_to_provide(
    down: dict[str, Any], tools: list[dict[str, Any]], excused: set[str]
):
    m = _Mixin()
    m._failed_mcps = {"svc": _failed_row()}
    m._manifest = Manifest.model_validate(
        {
            "mcp": [{"title": "svc", "config": {"type": "http", "url": "http://x/mcp"}, **down}],
            "tools": [{"title": "mod", "module": "mod", **row} for row in tools],
        }
    )
    assert m._missing_tools_ignore() == excused


def test_live_mcp_status_snapshot():
    mcp_health._HEALTH.clear()
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"b", "a"}}
    m._failed_mcps = {"down": _failed_row(category="unreachable", message="slow")}
    mcp_health.record_success("svc")
    status = m._live_mcp_status()
    assert status["bound"] == {"svc": ["a", "b"]}
    assert status["failed"] == [
        {"title": "down", "status": "unavailable", "category": "unreachable", "message": "slow", "http_status": None}
    ]
    # Every bound and failed title carries a health block.
    assert set(status["health"]) == {"svc", "down"}
    # A called MCP shows its last success; the four fields are always present.
    assert status["health"]["svc"]["last_success"] is not None
    assert status["health"]["svc"]["consecutive_failures"] == 0
    # A never-called MCP carries the block at its empty values.
    assert status["health"]["down"] == {
        "last_success": None,
        "last_error": None,
        "consecutive_failures": 0,
        "failing_since": None,
    }


def test_load_mcps_early_returns_without_mcp():
    m = _Mixin()
    m._manifest = Manifest.model_validate({})
    assert asyncio.run(m._load_mcps()) == ([], [])


def _captured_start(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[float | None, float]]:
    """Replace the start loop's entry with one that records each server's wait and start budget."""
    seen: dict[str, tuple[float | None, float]] = {}

    async def fake_start_listing(run, *, title, key, wait, lifetime, on_late_outcome):
        seen[title] = (wait, lifetime)
        return []

    monkeypatch.setattr(mcp_probe_module, "start_listing", fake_start_listing)
    return seen


def _two_servers() -> Manifest:
    """``svc`` on the installation's start budget and ``slow`` on its own."""
    slow = _cfg("slow").model_copy(update={"probe_timeout_seconds": 60.0})
    return Manifest.model_validate({"mcp": [_cfg("svc").model_dump(), slow.model_dump()]})


def test_load_mcps_waits_the_short_reload_budget_during_a_rebuild(monkeypatch):
    # A RELOAD (epoch rebuild) waits only the SHORT reload budget, so an unreachable server can't
    # stall the reload gate / fleet convergence; the start itself keeps the full start budget.
    from tai42_skeleton.settings.cache import mcp_probe_timeout, mcp_reload_probe_timeout

    m = _Mixin()
    m._manifest = _two_servers()
    seen = _captured_start(monkeypatch)
    monkeypatch.setattr(lifecycle_module, "is_epoch_rebuild_in_progress", lambda: True)
    with owner_loop() as serving:
        bind_as_serving(m, serving)
        asyncio.run(m._load_mcps())
    assert seen == {
        "svc": (mcp_reload_probe_timeout(), mcp_probe_timeout()),
        "slow": (mcp_reload_probe_timeout(), 60.0),
    }
    assert mcp_reload_probe_timeout() < mcp_probe_timeout()  # short reload wait vs the start budget


def test_load_mcps_waits_the_whole_start_budget_at_cold_boot(monkeypatch):
    # Cold boot (no rebuild in progress) waits the whole start budget: it is one-time and may
    # legitimately wait for a server still coming up.
    from tai42_skeleton.settings.cache import mcp_probe_timeout

    m = _Mixin()
    m._manifest = _two_servers()
    seen = _captured_start(monkeypatch)
    monkeypatch.setattr(lifecycle_module, "is_epoch_rebuild_in_progress", lambda: False)
    with owner_loop() as serving:
        bind_as_serving(m, serving)
        asyncio.run(m._load_mcps())
    assert seen == {"svc": (None, mcp_probe_timeout()), "slow": (None, 60.0)}


def test_a_reload_lists_a_server_that_ignores_sigterm_without_waiting_for_its_end(monkeypatch, stdio_servers):
    m = _mixin(stdio_servers.entry("ignore-term"))
    monkeypatch.setattr(lifecycle_module, "is_epoch_rebuild_in_progress", lambda: True)
    with owner_loop() as serving:
        bind_as_serving(m, serving)
        successes, failures = on_loop(serving, m._load_mcps())
        assert len(stdio_servers.running) == 1
    assert failures == []
    assert [(config.title, [tool.name for tool in tools]) for config, tools in successes] == [("srv", ["ping"])]
    assert stdio_servers.running == set()


def test_a_boot_lists_a_server_that_comes_up_later_than_the_clients_connect_bound(monkeypatch, stdio_servers):
    end_every_bounded_connect(monkeypatch)
    m = _mixin(stdio_servers.entry())
    monkeypatch.setattr(lifecycle_module, "is_epoch_rebuild_in_progress", lambda: False)
    with owner_loop() as serving:
        bind_as_serving(m, serving)
        successes, failures = on_loop(serving, m._load_mcps())
    assert failures == []
    assert [(config.title, [tool.name for tool in tools]) for config, tools in successes] == [("srv", ["ping"])]


def test_probe_mcp_opens_its_client_through_the_clients_facet(monkeypatch):
    class _Client:
        async def list_tools(self):
            return [_FakeMcpTool()]

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            monkeypatch.setattr(app.clients, "client_ctx", client_ctx_yielding(_Client()))
            tools = await app._probe_mcp(_cfg("svc"))
            assert [t.name for t in tools] == ["ping"]

    asyncio.run(run())


class _UnusableSchemaTool:
    """An MCP tool whose empty union crashes the schema converter — the unusable-schema
    case the per-tool skip contains and the reload result must name."""

    name = "broken"
    description = "malformed"
    inputSchema: ClassVar[dict] = {"anyOf": []}
    outputSchema: ClassVar[dict] = {}
    title = None
    annotations = None
    icons = None


class _UsableSchemaTool:
    name = "good"
    description = "ok"
    inputSchema: ClassVar[dict] = {"type": "object", "properties": {"q": {"type": "string"}}}
    outputSchema: ClassVar[dict] = {}
    title = None
    annotations = None
    icons = None


def test_unusable_schema_tool_named_in_skipped_tools(monkeypatch):
    # A server advertising one unusable-schema tool + one usable one: the reload result
    # NAMES the skipped tool (``skipped_tools``) and still binds the usable one — the skip
    # is operator-visible on the result, not only in the log.
    manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    probe = AsyncMock(
        return_value=[
            cast(mcp.types.Tool, _UsableSchemaTool()),
            cast(mcp.types.Tool, _UnusableSchemaTool()),
        ]
    )
    monkeypatch.setattr(app, "_probe_mcp", probe)

    async def run():
        async with app.app_context(manifest):
            result = await reload_gate.run(lambda: app.admin.reload_mcp("svc"), reimports=False)

            assert result["status"] == "ok"
            assert result["skipped_tools"] == [{"name": "svc__broken", "reason": "unusable_schema"}]
            assert "svc__good" in result["tools"]
            assert "svc__broken" not in result["tools"]

    asyncio.run(run())


def test_a_boot_whose_include_names_an_unusable_schema_tool_binds_the_rest(monkeypatch, caplog):
    # The include names a usable tool and one the binder skips for its schema: the boot
    # comes up with the usable tool bound and the skip logged, never failing validation.
    manifest = Manifest.model_validate({"mcp": [{**_cfg("svc").model_dump(), "include": ["svc__good", "svc__broken"]}]})
    probe = AsyncMock(
        return_value=[
            cast(mcp.types.Tool, _UsableSchemaTool()),
            cast(mcp.types.Tool, _UnusableSchemaTool()),
        ]
    )
    monkeypatch.setattr(app, "_probe_mcp", probe)

    async def run():
        async with app.app_context(manifest):
            assert app._mcp_bound_tools["svc"] == {"svc__good"}
            assert app._mcp_skipped_tools["svc"] == {"svc__broken": "unusable_schema"}

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    assert any("unusable schema" in record.getMessage() for record in caplog.records)


# -- the listing outside a connection's act -------------------------------------------------------
#
# A managed OAuth entry over http whose real loopback server either lists without a credential or
# demands one; the connection's sealed record sits under the real resolver; every request, store
# read, lock take and token request is counted (``credential_path``). No door outside a connection's
# act resolves a connection, so none sends a credential. With no store configured nothing is kept.

_NEEDS_A_CONNECTION = (
    "acme needs a connection of connector acme: its tools are listed inside a connect, a reconnect or a "
    "sub-services act of it"
)


def _probe(m: _Mixin, config: TaiMCPConfig) -> Any:
    """The probe as the boot listing runs it: on a loop that is no refresh owner's, before the serving loop is bound."""
    return asyncio.run(m._probe_mcp(config, wait=BUDGET))


def _record(m: _Mixin, config: TaiMCPConfig) -> dict:
    """Probe ``config`` and record a failure as every door does; return the failure record (or ``{}``)."""
    try:
        _probe(m, config)
    except Exception as exc:
        m._record_failed_mcp(config, exc)
    return m._failed_mcps.get(config.title, {})


@pytest.mark.parametrize("refresh_owner_live", [False, True], ids=["boot", "build"])
def test_a_listing_outside_an_act_sends_no_credential_and_reads_no_connection(path, refresh_owner_live):
    path.connect(expires_in=-5)
    path.token_endpoint()
    path.mcp.reset(mcp_fakes.bearer_only("at-new"))
    m = _mixin(path.entry)
    if refresh_owner_live:
        with owner_loop() as loop:
            try:
                on_loop(loop, m._probe_mcp(path.entry, wait=BUDGET))
            except Exception as exc:
                m._record_failed_mcp(path.entry, exc)
        record = m._failed_mcps[path.entry.title]
    else:
        record = _record(m, path.entry)
    assert (record["category"], record["http_status"], record["message"]) == ("auth", 401, _NEEDS_A_CONNECTION)
    assert path.attempts == [None]
    assert (path.store.usable_reads, path.loads, path.locks, path.token_requests) == (0, 0, 0, 0)
    assert path.store.writes == 0


def test_a_managed_oauth_stdio_entry_is_listed_with_no_resolve(path, monkeypatch):
    path.connect(state="revoked")
    stdio = TaiMCPConfig(
        title="acme_mail_work",
        config=MCPConfig(type="stdio", command="uvx", args=["acme-mcp"]),
        managed=ConnectorRef(connector_id="acme", sub_service="mail"),
    )
    opened: list[dict] = []

    class _Client:
        async def list_tools(self):
            return [_FakeMcpTool()]

    @asynccontextmanager
    async def fake_ctx(client_cls, *args, **kwargs):
        opened.append(kwargs["config"])
        yield _Client()

    m = _mixin(stdio)
    monkeypatch.setattr(m.clients, "client_ctx", fake_ctx)
    assert [t.name for t in _probe(m, stdio)] == ["ping"]
    assert opened == [stdio.model_dump()]
    assert path.loads == 0


@pytest.mark.parametrize("server_policy", ["anonymous", "demands"])
def test_a_managed_form_entry_gets_one_request_and_no_store_read(path, server_policy):
    from tai42_contract.connectors.installed import InstalledConnector
    from tai42_contract.connectors.providers import (
        ConfigFieldSpec,
        ConnectorDescriptor,
        ConnectorWay,
        McpServerDescriptor,
        SubServiceDescriptor,
        WayCredential,
    )

    from tai42_skeleton.connectors.providers import registry

    statics = ConnectorDescriptor(
        id="statics",
        category="data",
        ways=[
            ConnectorWay(
                id="key",
                label="Key",
                credential=WayCredential(
                    kind="form", fields=[ConfigFieldSpec(key="api_key", label="Key", target="header")]
                ),
            )
        ],
        sub_services={
            "main": SubServiceDescriptor(
                id="main", display_name="Main", mcp_server=McpServerDescriptor(type="http", url=path.mcp.url)
            )
        },
    )
    registry.register_connector(
        InstalledConnector(item="statics", plugin="statics", display_name="Statics", connector=statics)
    )
    entry = TaiMCPConfig(
        title="statics_main",
        config=MCPConfig(type="http", url=path.mcp.url),
        managed=ConnectorRef(connector_id="statics", sub_service="main"),
    )
    path.mcp.reset(mcp_fakes.anonymous if server_policy == "anonymous" else mcp_fakes.bearer_only("x"))
    m = _mixin(entry)
    record = _record(m, entry)
    assert path.attempts == [None]
    assert (path.store.usable_reads, path.loads) == (0, 0)
    if server_policy == "anonymous":
        assert record == {}
    else:
        assert (record["category"], record["http_status"]) == ("auth", 401)


def test_a_hand_written_entry_gets_one_request_and_no_credential(path):
    hand = TaiMCPConfig(title="hand", config=MCPConfig(type="http", url=path.mcp.url))
    path.mcp.reset(mcp_fakes.bearer_only("x"))
    record = _record(_mixin(hand), hand)
    assert (record["category"], record["http_status"]) == ("auth", 401)
    assert path.attempts == [None]
    assert path.loads == 0


_ANONYMOUS_CASES = [
    "fresh token",
    "expired token, token endpoint never answers",
    "lock held by another holder",
    "store unreachable",
    "reconnect required",
    "refresh cooldown",
    "record missing",
]


@pytest.mark.parametrize("case", _ANONYMOUS_CASES)
def test_a_server_that_lists_without_a_credential_gets_one_request_and_no_store_lock_or_refresh(path, case):
    path.connect(expires_in=-5 if case.startswith("expired") else 3600)
    path.token_endpoint(delay=30)
    if case == "lock held by another holder":
        path.lock_held = True
    if case == "store unreachable":
        path.store.unreachable = True
    if case == "reconnect required":
        path.connect(state="revoked")
    if case == "refresh cooldown":
        path.cooldown = True
    if case == "record missing":
        path.store.blob = None
    path.mcp.reset(mcp_fakes.anonymous)
    m = _mixin(path.entry)
    with owner_loop() as loop:
        tools = on_loop(loop, m._probe_mcp(path.entry, wait=BUDGET))
    assert [t.name for t in tools] == ["ping"]
    assert path.attempts == [None]
    assert not any(path.mcp.authorizations)
    assert (path.loads, path.locks, path.token_requests) == (0, 0, 0)


@pytest.mark.parametrize("server_policy", ["demands", "anonymous"])
def test_a_forged_entry_is_listed_with_no_credential_ever(path, caplog, server_policy):
    path.connect()
    forged = TaiMCPConfig(
        title="borrowed",
        config=MCPConfig(type="http", url=path.mcp.url.replace("127.0.0.1", "localhost")),
        managed=ConnectorRef(connector_id="acme", sub_service="mail"),
    )
    path.mcp.reset(mcp_fakes.bearer_only("at-old") if server_policy == "demands" else mcp_fakes.anonymous)
    m = _mixin(forged)
    with caplog.at_level(logging.ERROR), owner_loop() as loop:
        try:
            on_loop(loop, m._probe_mcp(forged, wait=BUDGET))
        except Exception as exc:
            m._record_failed_mcp(forged, exc)
    assert path.attempts == [None]
    assert not any(path.mcp.authorizations)
    assert (path.loads, path.locks, path.token_requests) == (0, 0, 0)
    if server_policy == "demands":
        assert (m._failed_mcps["borrowed"]["category"], m._failed_mcps["borrowed"]["http_status"]) == ("auth", 401)
        assert any(r.levelno == logging.ERROR and "'borrowed'" in r.getMessage() for r in caplog.records)
    else:
        assert "borrowed" not in m._failed_mcps


# -- every door's listing, on each door's real loop --------------------------------------------------


def _door(m: _Mixin, door: str, config: TaiMCPConfig, loop: asyncio.AbstractEventLoop) -> Any:
    """Drive one listing of ``config`` through ``door``; return the door's outcome."""
    if door == "reload":
        return on_loop(loop, m._load_mcps())
    if door == "targeted reload":
        return on_loop(loop, m._reload_mcp(config.title))
    if door == "reload-failed":
        m._failed_mcps[config.title] = _failed_row()
        return on_loop(loop, m._reload_failed_mcps())
    return on_loop(loop, m._probe_and_apply_failed({config.title: config}))


def _bound(m: _Mixin, door: str, outcome: Any, title: str) -> bool:
    if door == "reload":
        successes, _failures = outcome
        return [cfg.title for cfg, _tools in successes] == [title]
    if door == "targeted reload":
        return outcome["status"] == "ok"
    results = outcome if door == "reload-failed" else outcome[0]
    return [r["status"] for r in results] == ["ok"]


@pytest.mark.parametrize("door", ["boot", "reload", "targeted reload", "reload-failed", "re-probe"])
def test_no_door_lists_a_protected_entry_with_a_credential(path, door):
    # Every door's listing runs with no principal bound: the entry stays unbound, recorded ``auth``, and
    # no connection is read, locked or refreshed for it.
    path.connect(expires_in=-5)
    path.token_endpoint()
    path.mcp.reset(mcp_fakes.bearer_only("at-old", "at-new"))
    m = _mixin(path.entry)
    with owner_loop() as loop:
        if door == "boot":
            successes, failures = asyncio.run(m._load_mcps())
            assert successes == []
            assert [cfg.title for cfg, _exc in failures] == [path.entry.title]
        else:
            if door == "re-probe":
                m._failed_mcps[path.entry.title] = _failed_row()
            assert not _bound(m, door, _door(m, door, path.entry, loop), path.entry.title)
    assert path.entry.title not in m._mcp_bound_tools
    assert set(path.attempts) == {None}
    assert (path.store.usable_reads, path.loads, path.locks, path.token_requests, path.store.writes) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("door", ["targeted reload", "re-probe"])
@pytest.mark.parametrize("entry_kind", ["expired token", "mismatched entry"])
def test_an_anonymous_listing_applies_with_no_refresh_and_no_eviction_error(path, door, entry_kind):
    path.connect(expires_in=-5)
    path.token_endpoint(delay=30)
    path.mcp.reset(mcp_fakes.anonymous)
    entry = path.entry
    if entry_kind == "mismatched entry":
        entry = TaiMCPConfig(
            title="borrowed",
            config=MCPConfig(type="http", url=path.mcp.url.replace("127.0.0.1", "localhost")),
            managed=ConnectorRef(connector_id="acme", sub_service="mail"),
        )
    m = _mixin(entry)
    with owner_loop() as loop:
        m._failed_mcps[entry.title] = _failed_row()
        assert _bound(m, door, _door(m, door, entry, loop), entry.title)
    assert path.token_requests == 0
    assert path.locks == 0


# -- the kept listing: bound with no request, asked by the reload route, written inside an act -------


class _KeptListings:
    """The kept listings as an in-memory store, wired over both modules that read or write them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[str, KeptListing] = {}

        async def read(title: str) -> KeptListing | None:
            return self.rows.get(title)

        async def keep(title: str, connector_id: str, tools) -> KeptListing:
            self.rows[title] = KeptListing(title, connector_id, list(tools), datetime.now(UTC))
            return self.rows[title]

        for module in (listing_module, mcp_probe_module):
            monkeypatch.setattr(module, "listing_store_configured", lambda: True)
            monkeypatch.setattr(module, "read_kept_listing", read)
        monkeypatch.setattr(listing_module, "keep_listing", keep)

    def hold(self, title: str, *names: str) -> None:
        tools = [mcp.types.Tool(name=name, inputSchema={"type": "object"}) for name in names]
        self.rows[title] = KeptListing(title, "acme", tools, datetime(2026, 1, 1, tzinfo=UTC))


@pytest.fixture
def kept(monkeypatch: pytest.MonkeyPatch) -> _KeptListings:
    return _KeptListings(monkeypatch)


@pytest.mark.parametrize("door", ["boot", "re-probe", "bind listed"])
def test_a_kept_listing_binds_on_every_door_with_no_request(path, kept, door):
    path.mcp.reset(mcp_fakes.bearer_only("at-old"))
    kept.hold(path.entry.title, "ping")
    m = _mixin(path.entry)
    with owner_loop() as loop:
        if door == "boot":
            successes, failures = on_loop(loop, m._load_mcps())
            assert ([cfg.title for cfg, _tools in successes], failures) == ([path.entry.title], [])
        elif door == "re-probe":
            m._failed_mcps[path.entry.title] = _failed_row()
            results, _still = on_loop(loop, m._probe_and_apply_failed({path.entry.title: path.entry}))
            assert [r["status"] for r in results] == ["ok"]
        else:
            m._failed_mcps[path.entry.title] = _failed_row(category="auth")
            assert [r["status"] for r in on_loop(loop, m._bind_listed_titles([path.entry.title]))] == ["ok"]
            assert path.entry.title in m._mcp_bound_tools
    assert path.attempts == []


def test_a_credential_less_answer_is_kept(path, kept):
    path.mcp.reset(mcp_fakes.anonymous)
    m = _mixin(path.entry)
    assert [t.name for t in _probe(m, path.entry)] == ["ping"]
    assert [t.name for t in kept.rows[path.entry.title].tools] == ["ping"]


def test_the_reload_route_asks_the_server_and_a_refusal_leaves_the_kept_listing_bound(path, kept):
    path.mcp.reset(mcp_fakes.bearer_only("at-old"))
    kept.hold(path.entry.title, "kept_tool")
    m = _mixin(path.entry)
    with owner_loop() as loop:
        outcome = on_loop(loop, m._reload_mcp(path.entry.title))
    assert outcome["status"] == "ok"
    assert path.attempts == [None]
    assert [t.name for t in kept.rows[path.entry.title].tools] == ["kept_tool"]


def test_an_act_lists_with_its_connection_as_its_principal_and_keeps_the_answer(path, kept):
    path.connect()
    path.mcp.reset(mcp_fakes.bearer_only("at-old"))
    m = _mixin(path.entry)
    listed = asyncio.run(m._list_entries_with_connection([path.entry.title], CONNECTION_ID, DEPLOYMENT_PRINCIPAL))
    assert listed == [path.entry.title]
    assert path.attempts == ["Bearer at-old"]
    assert [t.name for t in kept.rows[path.entry.title].tools] == ["ping"]
    assert path.entry.title not in m._failed_mcps


@pytest.mark.parametrize(
    ("principal", "policy", "text"),
    [
        ("alice", mcp_fakes.anonymous, f"connection {CONNECTION_ID} is not yours"),
        (DEPLOYMENT_PRINCIPAL, mcp_fakes.bearer_only("other"), "401"),
    ],
    ids=["connection refused", "credential refused"],
)
def test_a_failed_act_listing_with_none_kept_records_auth_and_with_one_kept_records_nothing(
    path, kept, principal, policy, text
):
    path.connect()
    path.mcp.reset(policy)
    m = _mixin(path.entry)
    assert asyncio.run(m._list_entries_with_connection([path.entry.title], CONNECTION_ID, principal)) == []
    record = m._failed_mcps[path.entry.title]
    assert record["category"] == "auth"
    assert record["message"].startswith(f"{path.entry.title}: the listing with connection {CONNECTION_ID} failed: ")
    assert text in record["message"]
    assert path.entry.title not in kept.rows

    m._failed_mcps.clear()
    kept.hold(path.entry.title, "kept_tool")
    assert asyncio.run(m._list_entries_with_connection([path.entry.title], CONNECTION_ID, principal)) == []
    assert m._failed_mcps == {}
    assert [t.name for t in kept.rows[path.entry.title].tools] == ["kept_tool"]


def _listed(*names: str) -> AsyncMock:
    return AsyncMock(
        return_value=[mcp.types.Tool(name=name, inputSchema={"type": "object", "properties": {}}) for name in names]
    )


def _extended(title: str, extensions: dict[str, list[list[str]]]) -> Manifest:
    entry = {**_cfg(title).model_dump(), "extensions": extensions}
    return Manifest.model_validate({"extensions_modules": ["tests.app._fixtures.pause_extensions"], "mcp": [entry]})


@pytest.mark.parametrize(
    ("listed", "extensions", "bound", "skipped"),
    [
        (
            ("send-mail", "send_mail", "read"),
            {},
            {"svc__send_mail", "svc__read"},
            {"svc__send_mail": "svc__send_mail is taken by the manifest entry svc"},
        ),
        (("search", "svc_search"), {}, {"svc__search", "svc__svc_search"}, {}),
        (
            ("send_plainwrap", "send", "read"),
            {"svc__send": [["plainwrap"]]},
            {"svc__send_plainwrap", "svc__read"},
            {"svc__send": "svc__send_plainwrap is taken by the manifest entry svc"},
        ),
    ],
    ids=["two-spellings", "carries-the-title", "a-branch"],
)
def test_a_boot_skips_a_listed_tool_whose_name_or_branch_is_taken_and_binds_the_rest(
    monkeypatch, caplog, listed: tuple[str, ...], extensions: dict, bound: set[str], skipped: dict[str, str]
):
    monkeypatch.setattr(app, "_probe_mcp", _listed(*listed))

    async def run():
        async with app.app_context(_extended("svc", extensions)):
            assert app._mcp_bound_tools["svc"] == bound
            assert app._mcp_skipped_tools["svc"] == skipped
            assert app._failed_mcps == {}

    with caplog.at_level(logging.WARNING):
        asyncio.run(run())
    logged = [record.getMessage() for record in caplog.records]
    assert all(any(reason in line for line in logged) for reason in skipped.values())


def test_a_reload_answers_each_skipped_tool_with_its_reason(monkeypatch):
    too_long = "x" * 60
    monkeypatch.setattr(app, "_probe_mcp", _listed("send", "read", too_long))

    async def run():
        async with app.app_context(Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})):
            app._tool_binding.remove_tool("svc__read")
            app._mcp_bound_tools["svc"].discard("svc__read")

            @app.tools.tool(force=True, name="svc__read")
            def held() -> str:
                """The tool that holds the name."""
                return "held"

            result = await reload_gate.run(lambda: app.admin.reload_mcp("svc"), reimports=False)
            assert result == {
                "title": "svc",
                "status": "ok",
                "tools": ["svc__send"],
                "skipped_tools": [
                    {"name": "svc__read", "reason": "svc__read is taken by the platform"},
                    {"name": f"svc__{too_long}", "reason": f"svc__{too_long} is longer than 64 characters"},
                ],
            }

    asyncio.run(run())
