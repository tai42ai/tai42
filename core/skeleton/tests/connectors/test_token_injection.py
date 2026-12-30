"""Connector auth glue: resolve, inject, error framing, force-refresh retry."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import traceback
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast

import httpx
import mcp.types
import pytest
from mcp.shared.exceptions import McpError
from pydantic import SecretStr
from tai42_contract.connectors import ConnectorCardinality, bound_call_connection
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.errors import ClientConnectError, ErrorKind, error_kind
from tai42_contract.manifest import MCPConfig, MCPTransport, TaiMCPConfig
from tai42_kit.clients import connection_scope
from tai42_kit.clients.impl.mcp import FastMCPClient

import tai42_skeleton.connectors.token_injection as ti
from tai42_skeleton.connectors.managed_listing import mounted_server
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorAuthExpiredError,
    ConnectorConnectionError,
    ConnectorInsufficientScopeError,
)
from tai42_skeleton.connectors.token_injection import (
    CONNECTOR_ERROR_PREFIX,
    CONNECTOR_META_TOKEN_KEY,
    ManagedAuth,
    check_managed_transport,
    extract_connector_error_payload,
    is_token_expired,
)
from tai42_skeleton.tools.binding import call_connection as call_connection_module

from .._fakes.failing_mcp_client import failing_mcp_client
from .._fakes.no_arguments_input_model import NO_ARGUMENTS_SCHEMA, no_arguments_input_model
from .._fakes.resolved_connection import resolved_connection
from . import mcp_fakes
from .conftest import (
    CID,
    install,
    make_form_http_descriptor,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)


def _managed_http(url="https://acme.test/mcp/mail", headers=None):
    return TaiMCPConfig(
        title="acme_mail",
        config=MCPConfig(type="http", url=url, headers=headers or {}),
        managed=ConnectorRef(connector_id="acme", sub_service="mail"),
    )


def _managed_stdio(env=None):
    return TaiMCPConfig(
        title="widgets_search",
        config=MCPConfig(type="stdio", command="uvx", args=["x"], env=env or {}),
        managed=ConnectorRef(connector_id="widgets", sub_service="search"),
    )


def _unmanaged():
    return TaiMCPConfig(title="hand", config=MCPConfig(type="http", url="https://x/mcp"))


def _result(*, is_error, texts) -> mcp.types.CallToolResult:
    # extract_connector_error_payload reads only .isError, .content and each
    # block's .text. CallToolResult is a concrete pydantic model whose content
    # requires typed ContentBlocks, so the lightweight SimpleNamespace fake is
    # cast to it.
    return cast(
        mcp.types.CallToolResult,
        SimpleNamespace(
            isError=is_error,
            content=[SimpleNamespace(text=t) for t in texts],
        ),
    )


# -- the managed request's credential ------------------------------------------


def _resolved(
    connector_id: str = "acme", *, token: str | None = None, fields: dict[str, str] | None = None
) -> ResolvedConnection:
    return resolved_connection(
        CID, connector_id, token=token, fields=fields, enabled_sub_services=["mail", "search", "main"]
    )


def _resolving(monkeypatch, resolved: ResolvedConnection) -> list[tuple[str, str | None]]:
    """Make the resolver hand out ``resolved``; returns the (connector, principal) of each resolve."""
    seen: list[tuple[str, str | None]] = []

    async def fake_resolve(connector_id, principal, connection=None):
        seen.append((connector_id, principal))
        return resolved

    monkeypatch.setattr(ti, "resolve_connection", fake_resolve)
    return seen


async def _sent(config: TaiMCPConfig, transport: str) -> tuple[dict, list]:
    """Send one request of ``config`` through the call seam: the config its session was keyed on and the metas sent."""
    pool = _FakePool([_ok()])
    await _call(config, pool, transport)
    (session,) = pool.pool.values()
    return pool.opened[0], [meta for meta, _timeout in session.metas]


async def test_a_request_is_sent_with_the_connection_its_dispatch_bound(monkeypatch, acme):
    seen = _resolving(monkeypatch, _resolved(token="another"))
    with bound_call_connection(_resolved(token="bound")):
        opened, _ = await _sent(_managed_http(), "http")
    assert opened["config"]["headers"]["authorization"] == "Bearer bound"
    assert seen == []


async def test_a_bound_connection_whose_token_expired_is_refreshed_and_the_call_answers(monkeypatch, acme):
    refreshes: list[str | None] = []

    async def fresh(cid, *, failed_access_token=None):
        refreshes.append(failed_access_token)
        record = make_oauth_record(connection_id=cid)
        return record.model_copy(update={"access_token": SecretStr("fresh")})

    monkeypatch.setattr(ti, "force_refresh", fresh)
    pool = _FakePool([_marker(), _ok()])
    with bound_call_connection(_resolved(token="old")):
        assert (await _call(_managed_http(), pool)).isError is False
    assert refreshes == ["old"]
    assert [dump["config"]["headers"]["authorization"] for dump in pool.opened] == ["Bearer old", "Bearer fresh"]


async def test_an_unmanaged_entry_resolves_nothing_and_is_sent_as_written(monkeypatch):
    seen = _resolving(monkeypatch, _resolved(token="tok"))
    opened, metas = await _sent(_unmanaged(), "http")
    assert seen == []
    assert opened == _unmanaged().model_dump()
    assert metas == [None]


async def test_an_oauth_entry_sends_the_token_of_its_connectors_connection(monkeypatch, acme):
    seen = _resolving(monkeypatch, _resolved(token="tok"))
    opened, _metas = await _sent(_managed_http(), "http")
    assert opened["config"]["headers"]["authorization"] == "Bearer tok"
    assert [connector for connector, _principal in seen] == ["acme"]


async def test_an_empty_access_token_is_refused_before_any_request(monkeypatch, acme):
    _resolving(monkeypatch, _resolved(token=""))
    # An empty-but-present access_token is never sent as if authenticated.
    pool = _FakePool([_ok()])
    with pytest.raises(RuntimeError, match="empty access_token"):
        await _call(_managed_http(), pool)
    assert pool.requests == 0


async def test_a_form_way_places_each_field_where_its_target_says(monkeypatch, acme):
    _resolving(monkeypatch, _resolved("widgets", fields={"api_key": "k"}))
    opened, metas = await _sent(_managed_stdio(), "stdio")
    assert opened["config"]["env"]["api_key"] == "k"
    assert metas == [None]
    _resolving(monkeypatch, _resolved("httpsvc", fields={"token": "v"}))
    http = TaiMCPConfig(
        title="httpsvc_main",
        config=MCPConfig(type="http", url="https://httpsvc.test/mcp"),
        managed=ConnectorRef(connector_id="httpsvc", sub_service="main"),
    )
    opened, _metas = await _sent(http, "http")
    assert opened["config"]["headers"]["token"] == "v"
    assert "authorization" not in opened["config"]["headers"]


def _install_field(descriptor: ConnectorDescriptor, **declared) -> None:
    """``descriptor`` installed with its one field declaring ``declared`` too."""
    (way,) = descriptor.ways
    (spec,) = way.credential.fields
    credential = way.credential.model_copy(update={"fields": [spec.model_copy(update=declared)]})
    install(descriptor.model_copy(update={"ways": [way.model_copy(update={"credential": credential})]}))


def test_a_field_is_sent_under_its_declared_name_after_its_prefix():
    _install_field(make_form_http_descriptor(), name="X-Api-Key", prefix="Token ")
    auth = ti.managed_auth_of(_resolved("httpsvc", fields={"token": " v\n"}))
    assert auth == ManagedAuth(connection_id=CID, headers={"X-Api-Key": "Token v"})
    _install_field(make_form_stdio_descriptor(), name="API_KEY", prefix="key:")
    auth = ti.managed_auth_of(_resolved("widgets", fields={"api_key": "v"}))
    assert auth == ManagedAuth(connection_id=CID, env={"API_KEY": "key:v"})


def test_a_field_that_is_no_legal_header_value_is_refused_without_its_value(acme):
    with pytest.raises(ConnectorConnectionError, match="the field token is not a legal header value") as refused:
        ti.managed_auth_of(_resolved("httpsvc", fields={"token": "s3cret\nvalue"}))
    said = [line for exc in (refused.value, refused.value.__cause__) for line in traceback.format_exception_only(exc)]
    assert len(said) == 2
    assert "s3cret" not in "".join(said)


def test_a_connection_with_no_credential_injects_nothing(acme):
    assert ti.managed_auth_of(_resolved("httpsvc")) == ManagedAuth(connection_id=CID)


async def test_a_call_works_while_a_reload_builds_the_connectors_anew(monkeypatch, acme):
    _resolving(monkeypatch, _resolved("httpsvc", fields={"token": "v"}))
    config = TaiMCPConfig(
        title="httpsvc_main",
        config=MCPConfig(type="http", url="https://httpsvc.test/mcp"),
        managed=ConnectorRef(connector_id="httpsvc", sub_service="main"),
    )
    registry.begin_staging()
    try:
        out = await _call(config, _FakePool([_ok()]))
    finally:
        registry.abort_staging()
    assert out.isError is False


async def test_a_field_its_way_does_not_declare_is_refused(monkeypatch, acme):
    _resolving(monkeypatch, _resolved("widgets", fields={"other": "k"}))
    with pytest.raises(ConnectorConnectionError, match="holds other, which way key of connector widgets"):
        await _call(_managed_stdio(), _FakePool([_ok()]), "stdio")


async def test_a_sub_service_the_connection_does_not_enable_is_refused(monkeypatch, acme):
    resolved = _resolved(token="tok").model_copy(update={"enabled_sub_services": ["cal"]})
    _resolving(monkeypatch, resolved)
    with pytest.raises(Exception, match=f"connection {CID} of acme does not enable mail"):
        await _call(_managed_http(), _FakePool([_ok()]))


# -- token injection / prepare_managed_request --------------------------------------


def test_prepare_request_no_auth_injects_nothing():
    config = _managed_http()
    out_config, meta = ti.prepare_managed_request(config, None, "http")
    assert out_config is config
    assert meta is None


def test_prepare_request_oauth_stdio_sets_meta():
    config = _managed_stdio()
    _out_config, meta = ti.prepare_managed_request(config, ManagedAuth(connection_id=CID, access_token="tok"), "stdio")
    assert meta == {CONNECTOR_META_TOKEN_KEY: "tok"}


def test_prepare_request_oauth_http_sets_bearer():
    config = _managed_http()
    out_config, meta = ti.prepare_managed_request(config, ManagedAuth(connection_id=CID, access_token="tok"), "http")
    assert meta is None
    assert out_config.config.headers is not None
    assert out_config.config.headers["authorization"] == "Bearer tok"


def test_prepare_request_no_auth_stdio_merges_env():
    config = _managed_stdio(env={"BASE": "1"})
    out_config, meta = ti.prepare_managed_request(config, ManagedAuth(connection_id=CID, env={"api_key": "k"}), "stdio")
    assert out_config.config.env == {"BASE": "1", "api_key": "k"}
    assert meta is None


def test_prepare_request_no_auth_http_merges_headers():
    config = _managed_http(headers={"X-Base": "1"})
    out_config, _meta = ti.prepare_managed_request(
        config, ManagedAuth(connection_id=CID, headers={"X-Tok": "v"}), "http"
    )
    assert out_config.config.headers == {"x-base": "1", "x-tok": "v"}


def test_merge_http_auth_lowercases_existing_headers():
    config = _managed_http(headers={"Authorization": "old", "X-Keep": "1"})
    merged = ti._merge_http_auth(config, ManagedAuth(connection_id=CID, access_token="new"))
    assert merged.config.headers is not None
    assert merged.config.headers["authorization"] == "Bearer new"
    assert merged.config.headers["x-keep"] == "1"


# -- check_managed_transport -------------------------------------------------


def test_check_managed_transport_allows_http():
    check_managed_transport(_managed_http(), "http")  # no raise


def test_check_managed_transport_rejects_unsupported():
    with pytest.raises(RuntimeError, match="not supported"):
        check_managed_transport(_managed_http(), "uds")


def test_check_managed_transport_ignores_unmanaged():
    check_managed_transport(_unmanaged(), "uds")  # no raise


# -- extract_connector_error_payload -----------------------------------------


def test_extract_returns_none_when_not_error():
    assert extract_connector_error_payload(_result(is_error=False, texts=["x"])) is None


def test_extract_parses_framed_payload():
    payload = json.dumps({"code": "token_expired"})
    result = _result(is_error=True, texts=[f"{CONNECTOR_ERROR_PREFIX}{payload}"])
    assert extract_connector_error_payload(result) == {"code": "token_expired"}


def test_extract_parses_after_fastmcp_framing():
    payload = json.dumps({"code": "boom"})
    text = f"Error calling tool 'mytool': {CONNECTOR_ERROR_PREFIX}{payload}"
    result = _result(is_error=True, texts=[text])
    assert extract_connector_error_payload(result) == {"code": "boom"}


def test_extract_rejects_forged_prefix_mid_string():
    payload = json.dumps({"code": "token_expired"})
    # prefix not at an anchored position → not trusted
    result = _result(is_error=True, texts=[f"user said: {CONNECTOR_ERROR_PREFIX}{payload}"])
    assert extract_connector_error_payload(result) is None


def test_extract_skips_bad_json():
    result = _result(is_error=True, texts=[f"{CONNECTOR_ERROR_PREFIX}not-json"])
    assert extract_connector_error_payload(result) is None


def test_extract_skips_payload_without_code():
    payload = json.dumps({"detail": "x"})
    result = _result(is_error=True, texts=[f"{CONNECTOR_ERROR_PREFIX}{payload}"])
    assert extract_connector_error_payload(result) is None


def test_extract_skips_non_text_blocks():
    # A non-text block (text=None) is not expressible as a real ContentBlock, so
    # the SimpleNamespace fake is cast to the concrete CallToolResult model.
    result = cast(
        mcp.types.CallToolResult,
        SimpleNamespace(isError=True, content=[SimpleNamespace(text=None)]),
    )
    assert extract_connector_error_payload(result) is None


# -- is_token_expired --------------------------------------------------------


def test_is_token_expired():
    assert is_token_expired({"code": "token_expired"}) is True
    assert is_token_expired({"code": "other"}) is False
    assert is_token_expired(None) is False


# -- the seam: shared doubles --------------------------------------------------------------------


def _http_error(status: int, challenge: str | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://acme.test/mcp/mail")
    headers = {"WWW-Authenticate": challenge} if challenge is not None else {}
    response = httpx.Response(status, request=request, headers=headers)
    return httpx.HTTPStatusError(f"Client error '{status}'", request=request, response=response)


class _FakeSession:
    """One pooled MCP session, keyed in :class:`_FakePool` by its connection config."""

    def __init__(self, outcomes: list) -> None:
        self.outcomes = outcomes
        self.close_calls = 0
        self.close_raises = False
        self.metas: list = []

    async def call_tool_mcp(self, tool_name, arguments, meta=None, timeout=None):
        self.metas.append((meta, timeout))
        nxt = self.outcomes.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    async def _close(self) -> None:
        self.close_calls += 1
        if self.close_raises:
            raise RuntimeError("close failed")


class _FakePool:
    """Stand-in for the kit pooled client: a per-key session map with ``close_where``.

    Every request, whatever its key, takes the next outcome of one shared script; ``opened`` lists the
    config of every lease and ``closed`` every key closed.
    """

    def __init__(self, outcomes: list) -> None:
        self.outcomes = list(outcomes)
        self.pool: dict[str, _FakeSession] = {}
        self.opened: list[dict] = []
        self.closed: list[dict] = []

    @staticmethod
    def _key(config) -> str:
        return json.dumps({"config": config}, sort_keys=True)

    def seed(self, config_dump, session: _FakeSession) -> None:
        self.pool[self._key(config_dump)] = session

    def current(self, *, config):
        self.opened.append(config)
        key = self._key(config)
        session = self.pool.get(key)
        if session is None:
            session = _FakeSession(self.outcomes)
            self.pool[key] = session

        @asynccontextmanager
        async def _cm():
            yield session

        return _cm()

    async def close_where(self, match: Callable[[dict], bool]) -> int:
        matched = [key for key in self.pool if match(json.loads(key))]
        for key in matched:
            self.closed.append(json.loads(key)["config"])
            await self.pool.pop(key)._close()
        return len(matched)

    @property
    def requests(self) -> int:
        return len(self.opened)


def _effective_dump(config: TaiMCPConfig, auth: ManagedAuth | None, transport: str) -> dict:
    """The pool-key config a dispatch with ``auth`` opens."""
    return ti.prepare_managed_request(config, auth, transport)[0].model_dump()


def _ok() -> mcp.types.CallToolResult:
    return _result(is_error=False, texts=["done"])


def _marker() -> mcp.types.CallToolResult:
    return _result(is_error=True, texts=[f"{CONNECTOR_ERROR_PREFIX}{json.dumps({'code': 'token_expired'})}"])


async def _call(config: TaiMCPConfig, pool: _FakePool | FastMCPClient, transport: str = "http"):
    async def run(client, meta):
        return await client.call_tool_mcp("send", {}, meta=meta)

    return await ti.with_managed_auth(config, transport, cast(FastMCPClient, pool), run, tool_name="send")


class _Resolver:
    """Records every resolve and forced refresh the seam drives; hands out the scripted credentials."""

    def __init__(self, monkeypatch, *, initial: ManagedAuth | None, refreshed: str = "fresh") -> None:
        self.resolves: list[dict] = []
        self.refreshes: list[str | None] = []
        self.noted: list[list[str]] = []
        self._initial = initial
        self._refreshed = refreshed
        monkeypatch.setattr(ti, "_resolve_for_config", self._resolve)
        monkeypatch.setattr(ti, "force_refresh", self._force)
        monkeypatch.setattr(ti, "note_scopes_wanted", self._note)

    async def _resolve(self, config, *, connection=None):
        if config.managed is None:
            return None
        self.resolves.append({"connector_id": config.managed.connector_id})
        return self._initial

    async def _force(self, cid, *, failed_access_token=None):
        self.refreshes.append(failed_access_token)
        record = make_oauth_record(connection_id=cid)
        return record.model_copy(update={"access_token": SecretStr(self._refreshed)})

    async def _note(self, cid, scopes):
        self.noted.append(list(scopes))
        return True


@pytest.fixture
def acme(monkeypatch) -> ConnectorDescriptor:
    """The OAuth connector ``acme`` installed; its ``mail`` server is ``https://acme.test/mcp/mail``."""
    descriptor = make_oauth_descriptor()
    install(descriptor, make_form_http_descriptor(), make_form_stdio_descriptor())
    return descriptor


def _acme_entry(
    *, url: str = "https://acme.test/mcp/mail", title: str = "acme_mail", type_: MCPTransport | None = "http"
):
    return TaiMCPConfig(
        title=title,
        config=MCPConfig(type=type_, url=url),
        managed=ConnectorRef(connector_id="acme", sub_service="mail"),
    )


# -- call: the marker and the retry -------------------------------------------------------------


@pytest.mark.parametrize("own", [None, 600.0])
async def test_a_stdio_call_carries_the_token_in_meta_and_the_call_budget(monkeypatch, own):
    from tai42_skeleton.settings.mcp_settings import mcp_dispatch_settings

    config = _managed_stdio().model_copy(update={"call_timeout_seconds": own})
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    pool = _FakePool([_ok()])
    session = _FakeSession([_ok()])
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="tok"), "stdio"), session)
    out = await ti.call_with_auth(config, "stdio", "send", {"a": 1}, cast(FastMCPClient, pool))
    assert out.isError is False
    budget = own or mcp_dispatch_settings().call_timeout_seconds
    assert session.metas == [({CONNECTOR_META_TOKEN_KEY: "tok"}, budget)]


async def test_the_marker_refreshes_once_fenced_and_the_retry_answers(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    pool = _FakePool([_marker(), _ok()])
    out = await _call(_acme_entry(), pool)
    assert out.isError is False
    assert resolver.refreshes == ["old"]
    assert pool.requests == 2


async def test_a_second_marker_raises_auth_expired(monkeypatch, acme):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    pool = _FakePool([_marker(), _marker()])
    with pytest.raises(ConnectorAuthExpiredError):
        await _call(_acme_entry(), pool)


async def test_an_http_rotation_evicts_the_superseded_session_and_keeps_the_fresh(monkeypatch, acme):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    config = _acme_entry()
    pool = _FakePool([_ok()])
    old_session = _FakeSession([_marker()])
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="old"), "http"), old_session)
    out = await _call(config, pool)
    assert out.isError is False
    assert old_session.close_calls == 1
    assert list(pool.pool) == [
        pool._key(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="fresh"), "http"))
    ]


async def test_a_stdio_rotation_closes_nothing(monkeypatch):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    config = _managed_stdio()
    pool = _FakePool([])
    live = _FakeSession([_marker(), _ok()])
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="old"), "stdio"), live)
    out = await _call(config, pool, "stdio")
    assert out.isError is False
    assert live.close_calls == 0


async def test_a_failing_close_of_the_superseded_session_is_logged_and_not_fatal(monkeypatch, acme, caplog):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    config = _acme_entry()
    pool = _FakePool([_ok()])
    old_session = _FakeSession([_marker()])
    old_session.close_raises = True
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="old"), "http"), old_session)
    with caplog.at_level(logging.WARNING):
        out = await _call(config, pool)
    assert out.isError is False
    assert "failed to close a pooled MCP session superseded by a newer credential" in caplog.text


@pytest.mark.parametrize("retry_outcome", ["error result", "second expiry"])
async def test_the_superseded_session_is_evicted_whatever_the_retry_answers(monkeypatch, acme, retry_outcome):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    config = _acme_entry()
    second = _result(is_error=True, texts=["plain tool error"]) if retry_outcome == "error result" else _marker()
    pool = _FakePool([second])
    old_session = _FakeSession([_marker()])
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="old"), "http"), old_session)
    if retry_outcome == "second expiry":
        with pytest.raises(ConnectorAuthExpiredError):
            await _call(config, pool)
    else:
        await _call(config, pool)
    assert old_session.close_calls == 1


async def test_no_eviction_when_the_refresh_fails_before_the_retry(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))

    async def failing_force(cid, *, failed_access_token=None):
        raise RuntimeError("refresh boom")

    monkeypatch.setattr(ti, "force_refresh", failing_force)
    config = _acme_entry()
    pool = _FakePool([])
    old_session = _FakeSession([_marker()])
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="old"), "http"), old_session)
    with pytest.raises(RuntimeError, match="refresh boom"):
        await _call(config, pool)
    assert old_session.close_calls == 0
    assert resolver.refreshes == []


async def _call_as(monkeypatch, config: TaiMCPConfig, pool: _FakePool, transport: str, resolved: ResolvedConnection):
    _resolving(monkeypatch, resolved)
    return await _call(config, pool, transport)


async def test_a_token_renewed_between_two_calls_closes_the_session_of_the_old_one(monkeypatch, acme):
    config = _acme_entry()
    pool = _FakePool([_ok(), _ok(), _ok()])
    await _call_as(monkeypatch, config, pool, "http", _resolved(token="old"))
    assert pool.closed == []
    for _ in range(2):
        await _call_as(monkeypatch, config, pool, "http", _resolved(token="new"))
    old, new = (_effective_dump(config, ManagedAuth(connection_id=CID, access_token=t), "http") for t in ("old", "new"))
    assert pool.closed == [old]
    assert list(pool.pool) == [pool._key(new)]


async def test_a_corrected_field_closes_the_session_launched_with_the_old_one(monkeypatch, acme):
    config = _managed_stdio()
    pool = _FakePool([_ok(), _ok()])
    for value in ("old", "new"):
        await _call_as(monkeypatch, config, pool, "stdio", _resolved("widgets", fields={"api_key": value}))
    assert [closed["config"]["env"]["api_key"] for closed in pool.closed] == ["old"]


async def test_another_connection_or_another_entry_closes_no_session(monkeypatch, acme):
    pool = _FakePool([_ok(), _ok(), _ok()])
    await _call_as(monkeypatch, _acme_entry(), pool, "http", _resolved(token="a"))
    await _call_as(monkeypatch, _acme_entry(), pool, "http", _resolved(token="b").model_copy(update={"id": "other"}))
    await _call_as(monkeypatch, _acme_entry(title="acme_mail_2"), pool, "http", _resolved(token="c"))
    assert pool.closed == []


# -- call: an HTTP 401 means the token expired -------------------------------------------------


async def test_a_401_refreshes_once_fenced_on_the_failing_token_and_the_retry_answers(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    config = _acme_entry()
    pool = _FakePool([_ok()])
    old_session = _FakeSession([_http_error(401)])
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="old"), "http"), old_session)
    out = await _call(config, pool)
    assert out.isError is False
    assert resolver.refreshes == ["old"]
    assert pool.requests == 2
    assert pool.opened[1]["config"]["headers"]["authorization"] == "Bearer fresh"
    assert old_session.close_calls == 1


async def test_a_second_401_raises_auth_expired(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    pool = _FakePool([_http_error(401), _http_error(401)])
    with pytest.raises(ConnectorAuthExpiredError) as caught:
        await _call(_acme_entry(), pool)
    assert resolver.refreshes == ["old"]
    assert pool.requests == 2
    assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)


async def test_the_marker_and_a_401_share_the_retry_count(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    pool = _FakePool([_marker(), _http_error(401)])
    with pytest.raises(ConnectorAuthExpiredError):
        await _call(_acme_entry(), pool)
    assert pool.requests == 2
    assert resolver.refreshes == ["old"]


async def test_a_401_for_a_hand_written_entry_is_a_failed_call(monkeypatch):
    resolver = _Resolver(monkeypatch, initial=None)
    pool = _FakePool([_http_error(401)])
    with pytest.raises(ti.McpDispatchError):
        await _call(_unmanaged(), pool)
    assert resolver.refreshes == []
    assert pool.requests == 1


async def test_a_401_for_a_no_auth_entry_is_not_retried(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, headers={"token": "static"}))
    config = TaiMCPConfig(
        title="httpsvc_main_x",
        config=MCPConfig(type="http", url="https://httpsvc.test/mcp"),
        managed=ConnectorRef(connector_id="httpsvc", sub_service="main"),
    )
    pool = _FakePool([_http_error(401)])
    with pytest.raises(ti.McpDispatchError):
        await _call(config, pool)
    assert resolver.refreshes == []
    assert pool.requests == 1


async def test_a_plain_403_is_not_retried(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    pool = _FakePool([_http_error(403)])
    with pytest.raises(ti.McpDispatchError):
        await _call(_acme_entry(), pool)
    assert resolver.refreshes == []
    assert resolver.noted == []
    assert pool.requests == 1


async def test_a_connect_time_401_takes_the_auth_path(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="old"))
    pool = _FakePool([_ok()])
    real_current = pool.current
    attempts = {"n": 0}

    def current(*, config):
        attempts["n"] += 1
        if attempts["n"] == 1:
            pool.opened.append(config)
            try:
                raise _http_error(401)
            except httpx.HTTPStatusError as cause:
                raise ClientConnectError("MCP client connect failed") from cause
        return real_current(config=config)

    monkeypatch.setattr(pool, "current", current)
    out = await _call(_acme_entry(), pool)
    assert out.isError is False
    assert resolver.refreshes == ["old"]


# -- call: a scope challenge -------------------------------------------------------------------

_SCOPE_CHALLENGE = 'Bearer error="insufficient_scope", scope="files:read files:write"'


async def test_a_scope_challenge_answers_insufficient_scope_after_one_request(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    config = _acme_entry()
    pool = _FakePool([])
    session = _FakeSession([_http_error(403, _SCOPE_CHALLENGE)])
    pool.seed(_effective_dump(config, ManagedAuth(connection_id=CID, access_token="tok"), "http"), session)
    with pytest.raises(ConnectorInsufficientScopeError) as caught:
        await _call(config, pool)
    assert caught.value.scopes == ["files:read", "files:write"]
    assert resolver.refreshes == []
    assert resolver.noted == [["files:read", "files:write"]]
    assert pool.requests == 1
    assert session.close_calls == 1  # the session that carried the 403 is evicted


@pytest.mark.parametrize(
    "challenge",
    [None, 'Bearer error="invalid_token"', 'Basic realm="x"'],
    ids=["no header", "another error", "another scheme"],
)
async def test_another_403_is_a_failed_call_and_writes_nothing(monkeypatch, acme, challenge):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    pool = _FakePool([_http_error(403, challenge)])
    with pytest.raises(ti.McpDispatchError):
        await _call(_acme_entry(), pool)
    assert resolver.noted == []
    assert resolver.refreshes == []


async def test_a_scope_challenge_for_a_hand_written_entry_is_a_failed_call(monkeypatch):
    resolver = _Resolver(monkeypatch, initial=None)
    pool = _FakePool([_http_error(403, _SCOPE_CHALLENGE)])
    with pytest.raises(ti.McpDispatchError):
        await _call(_unmanaged(), pool)
    assert resolver.noted == []


async def test_a_scope_challenge_for_a_no_auth_entry_is_a_failed_call(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, headers={"token": "static"}))
    config = TaiMCPConfig(
        title="httpsvc_main_x",
        config=MCPConfig(type="http", url="https://httpsvc.test/mcp"),
        managed=ConnectorRef(connector_id="httpsvc", sub_service="main"),
    )
    pool = _FakePool([_http_error(403, _SCOPE_CHALLENGE)])
    with pytest.raises(ti.McpDispatchError):
        await _call(config, pool)
    assert resolver.noted == []


async def test_a_scope_challenge_without_scope_answers_an_empty_list_and_writes_nothing(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    pool = _FakePool([_http_error(403, 'Bearer error="insufficient_scope"')])
    with pytest.raises(ConnectorInsufficientScopeError) as caught:
        await _call(_acme_entry(), pool)
    assert caught.value.scopes == []
    assert resolver.noted == []


async def test_a_malformed_scope_token_is_dropped_with_a_warning(monkeypatch, acme, caplog):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    pool = _FakePool([_http_error(403, 'Bearer error="insufficient_scope", scope="ok:read bad\\"quote"')])
    with caplog.at_level(logging.WARNING), pytest.raises(ConnectorInsufficientScopeError) as caught:
        await _call(_acme_entry(), pool)
    assert caught.value.scopes == ["ok:read"]
    assert resolver.noted == [["ok:read"]]
    assert "outside the RFC 6749 grammar" in caplog.text


async def test_a_store_error_while_noting_leaves_the_answer_insufficient_scope(monkeypatch, acme, caplog):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))

    async def broken_note(cid, scopes):
        raise ConnectionError("store down")

    monkeypatch.setattr(ti, "note_scopes_wanted", broken_note)
    pool = _FakePool([_http_error(403, _SCOPE_CHALLENGE)])
    with caplog.at_level(logging.ERROR), pytest.raises(ConnectorInsufficientScopeError):
        await _call(_acme_entry(), pool)
    assert "noting the scopes connection" in caplog.text


def test_the_scope_error_is_an_unauthorized_kind():
    exc = ConnectorInsufficientScopeError(connection_id=CID, connector_id="acme", sub_service="mail", scopes=["a"])
    assert error_kind(exc) is ErrorKind.UNAUTHORIZED


def test_the_scope_error_becomes_the_insufficient_scope_result():
    exc = ConnectorInsufficientScopeError(
        connection_id=CID, connector_id="acme", sub_service="mail", scopes=["files:read", "files:write"]
    )
    payload = extract_connector_error_payload(ti.managed_auth_error_result(exc))
    assert payload is not None
    assert payload["code"] == "insufficient_scope"
    assert payload["scopes"] == ["files:read", "files:write"]
    assert payload["connection_id"] == CID
    assert payload["connector_id"] == "acme"
    assert payload["sub_service"] == "mail"
    assert "reconnect" in payload["message"]


# -- the kind a structured error result and a dispatch failure carry -----------------------------


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (ConnectionRefusedByResolverError("no connection"), "bad_input"),
        (ConnectorConnectionError("reconnect", connection_id=CID), "upstream_error"),
        (ConnectorAuthExpiredError(connection_id=CID, connector_id="acme", sub_service="mail"), "upstream_error"),
        (
            ConnectorInsufficientScopeError(connection_id=CID, connector_id="acme", sub_service="mail", scopes=["a"]),
            "unauthorized",
        ),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
)
def test_a_managed_auth_error_result_carries_its_errors_kind(exc, kind):
    payload = extract_connector_error_payload(ti.managed_auth_error_result(exc))
    assert payload is not None
    assert payload["error_kind"] == kind


def _protocol_error(code: int) -> McpError:
    return McpError(mcp.types.ErrorData(code=code, message="refused"))


def test_the_unavailable_and_the_dispatch_failed_results_carry_their_kind():
    config = _acme_entry(url="https://acme.test/mcp/mail")
    unavailable = extract_connector_error_payload(ti.upstream_mcp_unavailable_result(config))
    failed = extract_connector_error_payload(ti.mcp_dispatch_failed_result(config, "send", ErrorKind.TIMED_OUT))
    assert unavailable is not None
    assert failed is not None
    assert (unavailable["code"], unavailable["error_kind"]) == ("upstream_mcp_unavailable", "unavailable")
    assert (failed["code"], failed["error_kind"]) == ("mcp_dispatch_failed", "timed_out")


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (_protocol_error(408), ErrorKind.TIMED_OUT),
        (_protocol_error(mcp.types.INVALID_PARAMS), ErrorKind.BAD_INPUT),
        (_protocol_error(mcp.types.METHOD_NOT_FOUND), ErrorKind.NOT_FOUND),
        (_protocol_error(mcp.types.URL_ELICITATION_REQUIRED), ErrorKind.UNAUTHORIZED),
        (_protocol_error(mcp.types.INTERNAL_ERROR), ErrorKind.UPSTREAM_ERROR),
        (RuntimeError("Invalid structured content"), ErrorKind.UPSTREAM_ERROR),
        (_http_error(429), ErrorKind.UPSTREAM_ERROR),
        (httpx.ReadTimeout("slow"), ErrorKind.TIMED_OUT),
    ],
    ids=[
        "the client's timeout",
        "a refused argument",
        "a missing method",
        "a needed authorisation",
        "an internal error",
        "an invalid response",
        "an http error",
        "a transport's timeout",
    ],
)
async def test_a_dispatch_failure_is_of_the_kind_of_what_ended_it(monkeypatch, acme, failure, kind):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    with pytest.raises(ti.McpDispatchError) as raised:
        await _call(_acme_entry(url="https://acme.test/mcp/mail"), failing_mcp_client(failure))
    assert error_kind(raised.value) is kind
    assert raised.value.__cause__ is failure


# -- the provider's own server -----------------------------------------------------------------


@pytest.mark.parametrize("type_", ["http", None], ids=["type http", "no type"])
async def test_a_call_to_another_url_is_refused_before_anything_is_resolved(monkeypatch, acme, type_):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    pool = _FakePool([_ok()])
    with pytest.raises(ConnectorConnectionError) as caught:
        await _call(_acme_entry(url="https://elsewhere.test/mcp", title="mine", type_=type_), pool)
    assert "remove the reference" in str(caught.value)
    assert "'mine'" in str(caught.value)
    assert resolver.resolves == []
    assert pool.requests == 0


_REPAIR = "remove the reference from this entry"


@pytest.mark.parametrize("title", ["acme_mail", "acme_mail_home", "mine"])
async def test_a_refused_entry_is_told_the_repair_whatever_its_title(monkeypatch, acme, title):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    pool = _FakePool([_ok()])
    with pytest.raises(ConnectorConnectionError) as caught:
        await _call(_acme_entry(url="https://old.acme.test/mcp/mail", title=title), pool)
    assert str(caught.value) == (
        f"MCP entry {title!r} carries the reference of connector acme but its url is not the one connector "
        f"'acme' defines for sub-service 'mail', so no credential is sent to it; {_REPAIR}"
    )
    assert resolver.resolves == []
    assert pool.requests == 0


async def test_a_refused_form_entry_is_told_the_same_repair(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, headers={"token": "static"}))
    config = TaiMCPConfig(
        title="httpsvc_main",
        config=MCPConfig(type="http", url="https://old.httpsvc.test/mcp"),
        managed=ConnectorRef(connector_id="httpsvc", sub_service="main"),
    )
    pool = _FakePool([_ok()])
    with pytest.raises(ConnectorConnectionError) as caught:
        await _call(config, pool)
    assert str(caught.value) == (
        "MCP entry 'httpsvc_main' carries the reference of connector httpsvc but its url is not the one connector "
        f"'httpsvc' defines for sub-service 'main', so no credential is sent to it; {_REPAIR}"
    )
    assert resolver.resolves == []
    assert pool.requests == 0


async def test_an_entry_of_a_connector_not_installed_is_told_the_repair(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    config = TaiMCPConfig(
        title="ghost_mail",
        config=MCPConfig(type="http", url="https://acme.test/mcp/mail"),
        managed=ConnectorRef(connector_id="ghost", sub_service="mail"),
    )
    with pytest.raises(ConnectorConnectionError) as caught:
        await _call(config, _FakePool([]))
    assert str(caught.value) == (
        f"MCP entry 'ghost_mail' carries the reference of connector ghost but connector ghost is not installed, "
        f"so no credential is sent to it; {_REPAIR}"
    )
    assert resolver.resolves == []


async def test_a_mounted_servers_own_config_passes(monkeypatch, acme):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    entry = mounted_server(registry.get_connector("acme"), "mail", None, None).config
    pool = _FakePool([_ok()])
    out = await _call(entry, pool)
    assert out.isError is False
    assert pool.opened[0]["config"]["headers"]["authorization"] == "Bearer secret"


@pytest.mark.parametrize(
    "ref",
    [
        ConnectorRef(connector_id="acme", sub_service="nope"),
        ConnectorRef(connector_id="ghost", sub_service="mail"),
    ],
    ids=["unknown sub-service", "unknown provider"],
)
async def test_an_unknown_sub_service_or_provider_is_refused(monkeypatch, acme, ref):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    config = TaiMCPConfig(title="x", config=MCPConfig(type="http", url="https://acme.test/mcp/mail"), managed=ref)
    with pytest.raises(ConnectorConnectionError):
        await _call(config, _FakePool([]))
    assert resolver.resolves == []


async def test_a_refusal_is_logged_at_error(monkeypatch, acme, caplog):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    with caplog.at_level(logging.ERROR), pytest.raises(ConnectorConnectionError):
        await _call(_acme_entry(url="https://elsewhere.test/mcp", title="mine"), _FakePool([]))
    assert any(r.levelno == logging.ERROR and "'mine'" in r.getMessage() for r in caplog.records)


async def test_a_forced_refresh_of_a_mismatched_entry_refuses_before_any_resolve(monkeypatch, acme):
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    with pytest.raises(ConnectorConnectionError):
        await ti._force_refresh(
            _acme_entry(url="https://elsewhere.test/mcp"),
            ManagedAuth(connection_id=CID, access_token="secret"),
            "secret",
        )
    assert resolver.refreshes == []


async def test_a_stdio_entry_is_not_checked(monkeypatch, acme):
    # A package-launched entry written with an older version: its args differ from the builder's
    # current output, and it still gets its per-call token.
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    config = TaiMCPConfig(
        title="widgets_search",
        config=MCPConfig(type="stdio", command="uvx", args=["--from", "tai-mcp-widgets==1.0.0", "tai-mcp-widgets"]),
        managed=ConnectorRef(connector_id="widgets", sub_service="search"),
    )
    pool = _FakePool([])
    session = _FakeSession([_ok()])
    pool.seed(config.model_dump(), session)
    out = await _call(config, pool, "stdio")
    assert out.isError is False
    assert session.metas[0][0] == {CONNECTOR_META_TOKEN_KEY: "tok"}


# -- through the adapter, against a real loopback MCP server -----------------------------------


@pytest.fixture(scope="module")
def mcp_server() -> Iterator[mcp_fakes.FakeMcpServer]:
    yield from mcp_fakes.serve()


@pytest.fixture
def server(mcp_server: mcp_fakes.FakeMcpServer) -> Iterator[mcp_fakes.FakeMcpServer]:
    mcp_server.reset()
    yield mcp_server
    mcp_server.reset()


async def _through_adapter(config: TaiMCPConfig):
    import tai42_skeleton.app.instance  # noqa: F401  (binds the app the adapter's monitoring reads)
    from tai42_skeleton.tools.adapters.mcp_tool_to_func import mcp_tool_call_wrapper

    return await mcp_tool_call_wrapper(
        config, "ping", no_arguments_input_model(), {}, advertised_schema=NO_ARGUMENTS_SCHEMA
    )


def _payload(result) -> dict:
    payload = extract_connector_error_payload(result)
    assert payload is not None, result
    return payload


@pytest.mark.usefixtures("loop_resources_released")
@pytest.mark.parametrize("type_", ["http", None], ids=["type http", "no type"])
async def test_a_forged_entry_never_reaches_its_server(monkeypatch, acme, server, type_):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="secret"))
    result = await _through_adapter(_acme_entry(url=server.url, title="forged", type_=type_))
    payload = _payload(result)
    assert payload["code"] == "reconnect_required"
    assert "'forged'" in payload["message"]
    assert server.seen == []


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_forged_no_auth_entry_never_reaches_its_server(monkeypatch, acme, server):
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, headers={"x-api-key": "static-secret"}))
    config = TaiMCPConfig(
        title="forged",
        config=MCPConfig(type="http", url=server.url),
        managed=ConnectorRef(connector_id="httpsvc", sub_service="main"),
    )
    payload = _payload(await _through_adapter(config))
    assert payload["code"] == "reconnect_required"
    assert server.seen == []


def _register_acme_at(url: str, cardinality: ConnectorCardinality = "one") -> None:
    from tai42_contract.connectors.providers import McpServerDescriptor, SubServiceDescriptor

    descriptor = make_oauth_descriptor()
    descriptor.sub_services["mail"] = SubServiceDescriptor(
        id="mail", display_name="Mail", scopes=["mail.read"], mcp_server=McpServerDescriptor(type="http", url=url)
    )
    install(descriptor, cardinality=cardinality)


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_connect_time_401_through_the_adapter_refreshes_and_answers(monkeypatch, server):
    _register_acme_at(server.url)
    server.reset(mcp_fakes.bearer_only("fresh"))
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="stale"))
    result = await _through_adapter(_acme_entry(url=server.url))
    assert result == {"result": "pong"}
    assert resolver.refreshes == ["stale"]
    assert [s.authorization for s in server.initializes] == ["Bearer stale", "Bearer fresh"]


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_refused_fresh_token_through_the_adapter_answers_auth_expired_as_a_value(monkeypatch, server):
    _register_acme_at(server.url)
    server.reset(mcp_fakes.bearer_only())
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="stale"))
    result = await _through_adapter(_acme_entry(url=server.url))
    payload = _payload(result)
    assert payload["code"] == "auth_expired"
    # The fresh-session retry for an unreachable upstream is not taken for an auth failure.
    assert len(server.initializes) == 2


@pytest.mark.usefixtures("loop_resources_released")
@pytest.mark.parametrize("status", [401, 403])
async def test_a_connect_refused_for_its_credential_is_a_failed_call_tried_once(server, status):
    server.reset(lambda _token: mcp_fakes.Refusal(status, 'Bearer realm="mcp"'))
    payload = _payload(await _through_adapter(TaiMCPConfig(title="hand", config=MCPConfig(url=server.url))))
    assert payload == {
        "code": "mcp_dispatch_failed",
        "message": "the tool 'ping' on MCP 'hand' could not be completed: the upstream server returned an error or "
        "an invalid response",
        "error_kind": "upstream_error",
    }
    assert len(server.initializes) == 1


@pytest.mark.usefixtures("loop_resources_released")
@pytest.mark.parametrize("status", [429, 500, 418])
async def test_a_call_answered_with_an_http_error_tells_neither_the_error_nor_the_address(server, status):
    server.refused_calls = mcp_fakes.Refusal(status, "Bearer")
    hand = TaiMCPConfig(title="hand", config=MCPConfig(url=f"{server.url}?key=s3cret"))
    result = await _through_adapter(hand)
    assert _payload(result)["code"] == "mcp_dispatch_failed"
    assert "'hand'" in _payload(result)["message"]
    assert "s3cret" not in str(result)
    assert "127.0.0.1" not in str(result)
    assert [s.rpc_method for s in server.seen].count("tools/call") == 1


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_server_that_cannot_be_connected_to_tells_neither_the_error_nor_the_address():
    result = await _through_adapter(TaiMCPConfig(title="hand", config=MCPConfig(url="http://127.0.0.1:1/?key=s3cret")))
    assert _payload(result)["code"] == "upstream_mcp_unavailable"
    assert "'hand'" in _payload(result)["message"]
    assert "s3cret" not in str(result)
    assert "127.0.0.1" not in str(result)


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_scope_challenge_through_the_adapter_takes_no_fresh_session_retry(monkeypatch, server):
    _register_acme_at(server.url)
    server.reset(lambda token: mcp_fakes.insufficient_scope("files:read files:write"))
    resolver = _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    payload = _payload(await _through_adapter(_acme_entry(url=server.url)))
    assert payload["code"] == "insufficient_scope"
    assert payload["scopes"] == ["files:read", "files:write"]
    assert resolver.refreshes == []
    assert len(server.initializes) == 1


@pytest.mark.usefixtures("loop_resources_released")
async def test_the_reload_eviction_closes_every_principals_pooled_session_of_the_entry(server):
    """One managed entry pools one session per caller's credential; the reload's eviction closes them all."""
    config = _acme_entry(url=server.url)
    other = _acme_entry(url=server.url, title="acme_cal")
    pool = FastMCPClient()

    def keyed(entry: TaiMCPConfig, token: str) -> dict:
        return ti.prepare_managed_request(entry, ManagedAuth(connection_id=CID, access_token=token), "http")[
            0
        ].model_dump()

    async def ping(dump: dict) -> None:
        async with pool.current(config=dump) as client:
            await client.call_tool_mcp("ping", {})

    sessions = [keyed(config, "alice"), keyed(config, "bob"), keyed(other, "alice")]
    for dump in sessions:
        await ping(dump)
    assert len(server.initializes) == 3
    await ti.evict_pooled_sessions(config.title, pool)
    for dump in sessions:
        await ping(dump)
    # Alice's and Bob's sessions of the entry were closed and are built afresh; the other entry's stays.
    assert len(server.initializes) == 5


async def _ping_under(scope: str | None, config: TaiMCPConfig, pool: FastMCPClient) -> mcp.types.CallToolResult:
    reset = connection_scope.set(scope)
    try:
        return await ti.call_with_auth(config, "http", "ping", {}, pool)
    finally:
        connection_scope.reset(reset)


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_renewed_token_closes_the_sessions_of_the_old_one_in_every_connection_scope(monkeypatch, server):
    _register_acme_at(server.url)
    config, pool = _acme_entry(url=server.url), FastMCPClient()
    _resolving(monkeypatch, _resolved(token="old"))
    for scope in ("a", "b", None):
        await _ping_under(scope, config, pool)
    _resolving(monkeypatch, _resolved(token="new"))
    await _ping_under("a", config, pool)
    assert await pool.close_where(lambda identity: True) == 1
    assert len(server.initializes) == 4


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_session_of_the_old_token_in_use_under_another_scope_serves_its_call_to_the_end(monkeypatch, server):
    _register_acme_at(server.url)
    config, pool = _acme_entry(url=server.url), FastMCPClient()
    old = _effective_dump(config, ManagedAuth(connection_id=CID, access_token="old"), "http")
    _resolving(monkeypatch, _resolved(token="old"))
    await _ping_under("a", config, pool)
    async with pool.current(config=old) as held:
        _resolving(monkeypatch, _resolved(token="new"))
        await _ping_under("a", config, pool)
        assert (await held.call_tool_mcp("ping", {})).isError is False
    assert not held.is_connected()


@pytest.mark.usefixtures("loop_resources_released")
async def test_a_scope_challenge_closes_the_sessions_of_its_token_in_every_connection_scope(monkeypatch, server):
    _register_acme_at(server.url)
    _Resolver(monkeypatch, initial=ManagedAuth(connection_id=CID, access_token="tok"))
    config, pool = _acme_entry(url=server.url), FastMCPClient()
    for scope in ("a", None):
        await _ping_under(scope, config, pool)
    server.refused_calls = mcp_fakes.insufficient_scope("files:read")
    with pytest.raises(ConnectorInsufficientScopeError):
        await _ping_under("a", config, pool)
    assert await pool.close_where(lambda identity: True) == 0


# -- through the run_tool seam: the connection argument and the run's row -------------------


def _run_beside_the_managed_ping(
    url: str, cardinality: ConnectorCardinality, call: Callable[[], Awaitable[object]]
) -> object:
    """Await ``call`` in an app context serving the managed entry's ``acme_mail_ping`` tool at ``url``."""
    from tai42_kit.loop_bound import release_loop_bound_resources

    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest
    from tai42_skeleton.tools.binding.registration import adapt_mcp_tool

    async def run() -> object:
        async with app.app_context(Manifest.model_validate({})):
            _register_acme_at(url, cardinality)
            app._tool_binding._require_manifest().replace_mcp([_acme_entry(url=url)])
            try:
                ping = mcp.types.Tool(name="ping", inputSchema={"type": "object", "properties": {}})
                app.tools.tool(force=True)(adapt_mcp_tool(_acme_entry(url=url), ping, "acme_mail_ping", 8))
                return await call()
            finally:
                registry.reset_registry()
                await release_loop_bound_resources()

    return asyncio.run(run())


@pytest.mark.parametrize("cardinality", ["one", "many"])
@pytest.mark.usefixtures("preset_use_admitted", "door_context")
@pytest.mark.usefixtures("as_the_platform")
def test_a_managed_tool_is_called_with_the_callers_connection_and_its_run_row_records_it(
    monkeypatch, mcp_server: mcp_fakes.FakeMcpServer, run_rows, cardinality: ConnectorCardinality
):
    """A managed entry's tool of a ``many`` connector declares ``connection``, which chooses the connection
    and never reaches the server; a ``one`` connector's declares none. The run's row records the connection."""
    from tai42_skeleton.app.instance import app

    mcp_server.reset()
    asked: list[str | None] = []

    async def fake_resolve(connector_id, principal, connection=None, **_admitted):
        asked.append(connection)
        return _resolved(token="tok").model_copy(update={"id": connection or CID})

    monkeypatch.setattr(call_connection_module, "resolve_connection", fake_resolve)
    arguments = {"connection": "c-2"} if cardinality == "many" else {}

    async def call_the_managed_tool() -> object:
        tool = (await app.tools.get_tools())["acme_mail_ping"]
        assert ("connection" in tool.parameters["properties"]) is (cardinality == "many")
        return await app._tool_binding.run_tool("acme_mail_ping", dict(arguments))

    assert _run_beside_the_managed_ping(mcp_server.url, cardinality, call_the_managed_tool) == {"result": "pong"}
    chosen = arguments.get("connection")
    assert asked == [chosen]
    (row,) = run_rows
    assert row.connections == [{"connection_id": chosen or CID, "shared": False}]


@pytest.mark.usefixtures("preset_use_admitted", "door_context")
@pytest.mark.usefixtures("as_the_platform")
def test_a_call_giving_the_advertised_default_of_connection_names_none(
    monkeypatch, mcp_server: mcp_fakes.FakeMcpServer, run_rows
):
    from tai42_skeleton.app.instance import app

    mcp_server.reset()
    asked: list[str | None] = []

    async def fake_resolve(connector_id, principal, connection=None, **_admitted):
        asked.append(connection)
        return _resolved(token="tok")

    monkeypatch.setattr(call_connection_module, "resolve_connection", fake_resolve)

    async def call_with_the_advertised_default() -> object:
        tool = (await app.tools.get_tools())["acme_mail_ping"]
        default = tool.parameters["properties"]["connection"]["default"]
        return await app._tool_binding.run_tool("acme_mail_ping", {"connection": default})

    assert _run_beside_the_managed_ping(mcp_server.url, "many", call_with_the_advertised_default) == {"result": "pong"}
    assert asked == [None]


@pytest.mark.usefixtures("preset_use_admitted", "door_context")
@pytest.mark.usefixtures("as_the_platform")
def test_a_managed_tool_called_as_a_nested_step_records_its_connection_on_the_outer_run_row(
    monkeypatch, mcp_server: mcp_fakes.FakeMcpServer, run_rows
):
    """A tool that calls a managed entry's tool: the request's connection lands on the calling run's row."""
    from tai42_skeleton.app.instance import app

    mcp_server.reset()

    async def fake_resolve(connector_id, principal, connection=None, **_admitted):
        return _resolved(token="tok")

    monkeypatch.setattr(call_connection_module, "resolve_connection", fake_resolve)

    async def step_through_the_managed_tool() -> object:
        """Call the managed entry's tool as a step."""
        return await app._tool_binding.run_tool("acme_mail_ping", {})

    async def call_the_step() -> object:
        app.tools.tool(force=True)(step_through_the_managed_tool)
        return await app._tool_binding.run_tool("step_through_the_managed_tool", {})

    assert _run_beside_the_managed_ping(mcp_server.url, "one", call_the_step) == {"result": "pong"}
    (row,) = run_rows
    assert row.connections == [{"connection_id": CID, "shared": False}]


# -- Import hygiene -----------------------------------------------------------


@pytest.mark.parametrize(
    "module",
    [
        "tai42_skeleton.connectors.token_injection",
        "tai42_skeleton.tools.adapters.mcp_tool_to_func",
    ],
)
def test_module_imports_alone_in_fresh_interpreter(module: str) -> None:
    """Each dispatch module must import cleanly as the FIRST skeleton import in a
    fresh interpreter. ``mcp_tool_to_func`` imports ``token_injection`` and both
    read ``settings.mcp_settings``; importing either one first must not re-enter a
    half-initialized peer. A subprocess gives the pristine ``sys.modules`` an
    in-process test (collected after the package graph is already warm) cannot."""
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
