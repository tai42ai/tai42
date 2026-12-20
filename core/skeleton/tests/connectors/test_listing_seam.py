"""The managed listing's doors, the shared server check's edges and the call seam's bookkeeping.

A network-free listing: ``open_client`` hands back a client whose ``list_tools`` answers by the
bearer the effective config carries, so each request is observable; the kept listings are an
in-memory store.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import mcp.types
import pytest
from pydantic import SecretStr
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectionCredential, ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import McpServerDescriptor, SubServiceDescriptor
from tai42_contract.manifest import MCPConfig, TaiMCPConfig

import tai42_skeleton.connectors.managed_listing as listing_mod
import tai42_skeleton.connectors.token_injection as ti
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime.own_server import own_server_refusal
from tai42_skeleton.connectors.runtime.refresh import ConnectorConnectionError, ConnectorRefreshFailingError
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.token_injection import ManagedAuth

from .._textless_errors import textless_errors
from .conftest import CID, installed, make_oauth_descriptor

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

    def hold(self, title: str, tools: list[mcp.types.Tool]) -> None:
        self.rows[title] = KeptListing(title, "acme", tools, datetime(2026, 1, 1, tzinfo=UTC))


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
    return ResolvedConnection(
        id=CID,
        connector_id="acme",
        shared=False,
        way="signin",
        enabled_sub_services=["mail"],
        expires_at=None,
        credential=ConnectionCredential(access_token=SecretStr(token)),
    )


@pytest.fixture
def acme() -> None:
    registry.reset_registry()
    registry.register_connector(installed(make_oauth_descriptor()))


# -- the listing outside a connection's act -----------------------------------------------------------


async def test_a_kept_listing_binds_with_no_request(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, ask_server=False) == KEPT_TOOLS
    assert server.seen == []


async def test_with_none_kept_the_answer_with_no_credential_is_kept(monkeypatch):
    kept = _Kept(monkeypatch)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, ask_server=False) == TOOLS
    assert server.seen == [None]
    assert kept.rows["acme_mail"].tools == TOOLS


@pytest.mark.parametrize("status", [401, 403])
async def test_with_none_kept_a_refusal_records_the_needs_a_connection_text(monkeypatch, status):
    kept = _Kept(monkeypatch)
    server = _Server({None: _status_error(status)})
    with pytest.raises(listing_mod.ManagedEntryNeedsConnectionError) as caught:
        await listing_mod.list_entry(_entry(), server.open, _run, ask_server=False)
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
        await listing_mod.list_entry(_entry(), server.open, _run, ask_server=False)


async def test_asking_the_server_replaces_the_kept_listing_with_its_answer(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, ask_server=True) == TOOLS
    assert server.seen == [None]
    assert kept.rows["acme_mail"].tools == TOOLS


@pytest.mark.parametrize("status", [401, 500])
async def test_asking_the_server_leaves_a_kept_listing_bound_on_any_failure(monkeypatch, caplog, status):
    kept = _Kept(monkeypatch)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: _status_error(status)})
    with caplog.at_level(logging.WARNING, logger=listing_mod.__name__):
        assert await listing_mod.list_entry(_entry(), server.open, _run, ask_server=True) == KEPT_TOOLS
    assert kept.writes == []
    assert "its listing kept at 2026-01-01T00:00:00+00:00 stays bound" in caplog.text


async def test_an_entry_that_is_not_managed_is_asked_as_it_is_and_kept_nowhere(monkeypatch):
    kept = _Kept(monkeypatch)
    kept.hold("hand", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    hand = TaiMCPConfig(title="hand", config=MCPConfig(type="http", url=URL))
    assert await listing_mod.list_entry(hand, server.open, _run, ask_server=False) == TOOLS
    assert kept.writes == []


async def test_with_no_store_nothing_is_read_or_kept(monkeypatch):
    kept = _Kept(monkeypatch, configured=False)
    kept.hold("acme_mail", KEPT_TOOLS)
    server = _Server({None: TOOLS})
    assert await listing_mod.list_entry(_entry(), server.open, _run, ask_server=False) == TOOLS
    assert kept.writes == []


# -- the listing inside a connection's act ------------------------------------------------------------


@pytest.mark.usefixtures("acme")
async def test_the_act_lists_with_the_named_connection_as_its_principal_and_keeps_the_answer(monkeypatch, caplog):
    kept = _Kept(monkeypatch)
    resolver = _Resolver(monkeypatch, _resolved("the-token"))
    server = _Server({"Bearer the-token": TOOLS})
    with caplog.at_level(logging.INFO, logger=listing_mod.__name__):
        result = await listing_mod.list_with_connection(_entry(), CID, "alice", server.open, _run)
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
        await listing_mod.list_with_connection(_entry(), CID, principal, server.open, _run)
    assert str(caught.value).startswith(f"acme_mail: the listing with connection {CID} failed: ")
    assert isinstance(caught.value.__cause__, cause)
    assert kept.writes == []


@pytest.mark.usefixtures("acme")
@textless_errors
async def test_a_failed_act_listing_whose_failure_gives_no_text_names_its_type(monkeypatch, error):
    _Kept(monkeypatch)
    _Resolver(monkeypatch, _resolved("t"))
    with pytest.raises(listing_mod.ActListingFailedError) as caught:
        await listing_mod.list_with_connection(_entry(), CID, "alice", _Server({"Bearer t": error}).open, _run)
    assert str(caught.value) == f"acme_mail: the listing with connection {CID} failed: {type(error).__name__}"


# -- the shared server check -----------------------------------------------------------------------


_LOOKALIKE_REFUSAL = (
    "MCP entry 'acme_mail_home' carries the reference of connector acme but its url is not the one connector "
    "'acme' defines for sub-service 'mail', so no credential is sent to it; install the item that ships the "
    "connector again to rewrite its entries, or remove the reference from this entry"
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
        await listing_mod.list_with_connection(config, CID, "alice", _Server({}).open, _run)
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


@pytest.mark.parametrize(
    ("close_error_of", "inside_except", "level"),
    [
        pytest.param(lambda refusal: refusal, True, logging.INFO, id="its-own-refusal-while-handled"),
        pytest.param(lambda refusal: refusal, False, logging.INFO, id="its-own-refusal"),
        pytest.param(
            lambda refusal: RuntimeError("socket not closed"), True, logging.WARNING, id="another-failure-while-handled"
        ),
        pytest.param(
            lambda refusal: ExceptionGroup("close", [refusal, RuntimeError("socket not closed")]),
            False,
            logging.WARNING,
            id="a-group-with-the-refusal-and-another-failure",
        ),
        pytest.param(lambda refusal: _status_error(500), False, logging.WARNING, id="another-refusal"),
    ],
)
async def test_closing_a_session_logs_its_own_refusal_quietly_and_anything_else_loudly(
    caplog, close_error_of, inside_except, level
):
    refusal = _status_error(401)
    close_error = close_error_of(refusal)

    class _Pool:
        async def close(self, *, config):
            raise close_error

    with caplog.at_level(logging.INFO, logger="tai42_skeleton.connectors.token_injection"):
        if inside_except:
            try:
                raise refusal
            except httpx.HTTPStatusError as handled:
                await ti._close_session(_Pool(), {}, handled, "under test")  # type: ignore[arg-type]
        else:
            await ti._close_session(_Pool(), {}, refusal, "under test")  # type: ignore[arg-type]
    [record] = [r for r in caplog.records if "pooled MCP session" in r.getMessage()]
    assert record.levelno == level
    assert (record.exc_info is not None) == (level == logging.WARNING)
