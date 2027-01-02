"""Unit tests for the token-injection + expired-token flow in ``mcp_tool_call_wrapper``.

These drive the full wrapper (resolve → transport branch → meta/header
injection → expiry detection → force_refresh → what is noted of the failed call) with a
scripted ``FastMCPClient``. The runtime resolver / force-refresher are
patched at the token-injection module's import site so the real
``_resolve_for_config`` / ``_force_refresh`` wrappers (is_managed
gating, ConnectorRef unwrap, empty-token rejection) still run.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Any
from unittest.mock import AsyncMock, patch

import mcp.types
import pytest
from mcp.shared.exceptions import McpError
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef, ResolvedConnection
from tai42_contract.errors import ClientConnectError, ClientDisconnectedError, ClientRequestNotRunError
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_contract.retry import FailureState, RetryLevel, failure_state, failure_state_scope
from tai42_contract.tools import tool_call_frame

# Import the app first so ``app`` is bound, so the adapter import
# chain resolves against a constructed app.
from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.command_server.refusals import CommandServerRefusedError
from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorErroredError,
    ConnectorInsufficientScopeError,
    ConnectorReconnectRequiredError,
    ConnectorStateRefusedError,
)
from tai42_skeleton.connectors.structured_errors import (
    CONNECTOR_ERROR_PREFIX,
    extract_connector_error_payload,
)
from tai42_skeleton.connectors.token_injection import (
    CONNECTOR_META_TOKEN_KEY,
    ManagedAuth,
)
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.adapters.mcp_tool_to_func import (
    SENT_ANSWER,
    SentAnswer,
    build_output_schema,
    mcp_tool_call_wrapper,
)
from tai42_skeleton.tools.mcp_start import McpStartPending, StartId
from tai42_skeleton.tools.naming import normalized_name
from tai42_skeleton.tools.run_value import tool_run_value

from .._fakes.failing_mcp_client import failing_mcp_client
from .._fakes.no_arguments_input_model import NO_ARGUMENTS_SCHEMA, no_arguments_input_model
from .._fakes.refused_credential import refused_call, unauthorized
from .._fakes.remote_mcp_tool import SERVER_TITLE, TOOL_NAME, WireClient, bind_remote_tool, served, wire
from .._fakes.resolved_connection import resolved_connection

CONN_ID = "11111111-1111-1111-1111-111111111111"

# Every managed entry here sits on its provider's own server.
pytestmark = pytest.mark.usefixtures("managed_providers")

_RESOLVER = "tai42_skeleton.connectors.token_injection._resolve_for_config"
_REFRESHER = "tai42_skeleton.connectors.token_injection._force_refresh"
_CONNECTION_RESOLVER = "tai42_skeleton.connectors.token_injection.resolve_connection"


def _resolved_with_token(connector_id: str, token: str) -> ResolvedConnection:
    """The resolver's answer: a connection of ``connector_id`` holding the access token ``token``."""
    return resolved_connection(CONN_ID, connector_id, token=token, enabled_sub_services=["inbox", "api"])


def _managed_config() -> TaiMCPConfig:
    return TaiMCPConfig(
        title="relay_inbox_work",
        config=MCPConfig(
            type="http",
            url="https://inbox.test/sse",
            headers={},
        ),
        managed=ConnectorRef(
            connector_id="relay",
            sub_service="inbox",
        ),
    )


# -- scripted client ----------------------------------------------------------


class _FakeMcpClient:
    """Minimal FastMCPClient stand-in. Yields a stub session per
    ``current(config=...)`` enter; the stub's ``call_tool_mcp`` pops the
    next scripted response (or raises the next scripted exception)."""

    def __init__(self, *, responses: list) -> None:
        # ``responses`` may contain either ``mcp.types.CallToolResult``
        # instances OR ``BaseException`` instances; the stub raises the
        # exception ones and returns the result ones.
        self._responses = list(responses)
        self.captured_metas: list = []
        self.captured_configs: list = []
        self.call_count = 0

    def current(self, *, config):
        self.captured_configs.append(config)
        return self._session()

    def _session(self):
        outer = self

        class _Session:
            async def __aenter__(self):
                return self

            @staticmethod
            async def __aexit__(*exc):
                return False

            @staticmethod
            async def call_tool_mcp(name, arguments, meta=None, timeout=None):
                outer.captured_metas.append(meta)
                outer.call_count += 1
                if not outer._responses:
                    raise AssertionError("fake client out of scripted responses")
                nxt = outer._responses.pop(0)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

        return _Session()


def _text_result(text: str, *, is_error: bool = False):
    return mcp.types.CallToolResult(
        content=[mcp.types.TextContent(type="text", text=text)],
        isError=is_error,
    )


def _hub_error_result(payload: dict):
    import json

    return _text_result(
        f"{CONNECTOR_ERROR_PREFIX}{json.dumps(payload)}",
        is_error=True,
    )


def _ok_result(payload: dict):
    import json

    return _text_result(json.dumps(payload), is_error=False)


_CLIENT = "tai42_skeleton.tools.adapters.mcp_tool_to_func.FastMCPClient"


async def _run_wrapper(*, client: Any, config: TaiMCPConfig):
    # The wrapper builds its own ``FastMCPClient`` — patch the class so it
    # returns the scripted fake (the ``current(config=...)`` contract matches).
    with patch(_CLIENT, return_value=client):
        return await mcp_tool_call_wrapper(
            config=config,
            tool_name="list_messages",
            tool_input_model=no_arguments_input_model(),
            tool_arguments={},
            advertised_schema=NO_ARGUMENTS_SCHEMA,
        )


async def _one_attempt(call: Awaitable[Any]) -> tuple[Any, FailureState | None]:
    """What one attempt of a call answers, or the failure it raises, and what is noted of it."""
    with failure_state_scope():
        try:
            answer = await call
        except Exception as exc:
            answer = exc
        return answer, failure_state()


def _error_of(result: Any) -> dict[str, Any]:
    payload = extract_connector_error_payload(result)
    assert payload is not None, result
    return payload


# -- build_output_schema (no caller mutation) --------------------------------


def test_build_output_schema_does_not_mutate_caller():
    """Unwrapping the ``{"result": ...}`` envelope must copy the nested schema,
    never write ``$defs`` back into the caller's ``mcp.Tool``."""
    output_schema = {
        "type": "object",
        "properties": {"result": {"type": "string"}},
        "$defs": {"Foo": {"type": "object"}},
    }
    tool = mcp.Tool(name="t", inputSchema={"type": "object"}, outputSchema=output_schema)

    inner = build_output_schema(tool)

    # The returned inner schema carries the hoisted $defs...
    assert inner["$defs"] == {"Foo": {"type": "object"}}
    # ...but the caller's own nested result schema is left untouched.
    assert tool.outputSchema is not None
    assert "$defs" not in tool.outputSchema["properties"]["result"]


# -- expired-token flow (http) ------------------------------------------------


def test_a_call_refused_with_a_401_renews_the_sign_in_and_says_it_was_not_made():
    """The server refuses the call before its tool runs: the token is renewed once and nothing is sent
    beside the call. The answer says so and names the connection, so a client can offer a reconnect."""
    resolver = AsyncMock(return_value=ManagedAuth(connection_id=CONN_ID, access_token="initial-token"))
    refresher = AsyncMock(return_value=None)
    client = _FakeMcpClient(responses=[refused_call()])

    with patch(_RESOLVER, new=resolver), patch(_REFRESHER, new=refresher):
        result, state = asyncio.run(_one_attempt(_run_wrapper(client=client, config=_managed_config())))

    assert client.call_count == 1
    assert client.captured_metas == [None]
    assert client.captured_configs[0]["config"]["headers"]["authorization"] == "Bearer initial-token"
    refresher.assert_awaited_once()
    assert refresher.await_args is not None
    assert refresher.await_args.args[2] == "initial-token"
    assert state is FailureState.NEVER_REACHED
    assert _error_of(result) == {
        "code": "auth_expired",
        "message": "the sign-in had expired before the call was run; it has been renewed; this call was not made",
        "error_kind": "upstream_error",
        "connection_id": CONN_ID,
        "connector_id": "relay",
        "sub_service": "inbox",
    }


@pytest.mark.parametrize("refusal", [ConnectorReconnectRequiredError, ConnectorErroredError])
def test_reconnect_required_surfaces_structured_error(refusal: type[ConnectorStateRefusedError]):
    """A connection ``revoked`` or in ``error`` is surfaced as a structured connector-error result
    (code ``reconnect_required``), not a raw exception, so a client can offer a reconnect instead
    of a generic error."""
    resolver = AsyncMock(side_effect=refusal("refused for good", connection_id=CONN_ID))
    client = _FakeMcpClient(responses=[])

    with patch(_RESOLVER, new=resolver):
        result = asyncio.run(_run_wrapper(client=client, config=_managed_config()))

    payload = extract_connector_error_payload(result)
    assert payload is not None
    assert payload["code"] == "reconnect_required"
    assert payload["connection_id"] == CONN_ID


@pytest.mark.parametrize(
    ("outcome", "state"),
    [(refused_call(), FailureState.NEVER_REACHED), (None, FailureState.RAN)],
    ids=["refused before the tool ran", "answered by the tool"],
)
def test_a_failing_refresh_propagates_and_what_is_known_of_the_call_stands(
    outcome: BaseException | None, state: FailureState
):
    resolver = AsyncMock(return_value=ManagedAuth(connection_id=CONN_ID, access_token="t1"))

    class _RefreshOutageError(RuntimeError):
        pass

    refresher = AsyncMock(side_effect=_RefreshOutageError("upstream OAuth down"))
    client = _FakeMcpClient(responses=[outcome or _hub_error_result({"code": "token_expired"})])

    with patch(_RESOLVER, new=resolver), patch(_REFRESHER, new=refresher):
        raised, noted = asyncio.run(_one_attempt(_run_wrapper(client=client, config=_managed_config())))

    assert isinstance(raised, _RefreshOutageError)
    assert noted is state


def test_a_refresh_refused_for_good_does_not_change_what_is_known_of_the_call():
    """The refresh's own refusal never reached a server; the tool that asked for it had run."""
    resolver = AsyncMock(return_value=ManagedAuth(connection_id=CONN_ID, access_token="t1"))
    refresher = AsyncMock(side_effect=ConnectorErroredError("refused for good", connection_id=CONN_ID))
    client = _FakeMcpClient(responses=[_hub_error_result({"code": "token_expired"})])

    with patch(_RESOLVER, new=resolver), patch(_REFRESHER, new=refresher):
        result, state = asyncio.run(_one_attempt(_run_wrapper(client=client, config=_managed_config())))

    assert _error_of(result)["code"] == "reconnect_required"
    assert state is FailureState.RAN


# -- stdio managed-call _meta-injection ---------------------------------------
#
# The stdio token injection path: a managed stdio config carries the resolved
# access token through the wrapper into ``client.call_tool_mcp(..., meta=...)``.


def _managed_stdio_config() -> TaiMCPConfig:
    return TaiMCPConfig(
        title="relay_inbox_work",
        config=MCPConfig(
            type="stdio",
            command="uvx",
            args=["--from", "git+ssh://git@example/repo", "inbox-mcp"],
        ),
        managed=ConnectorRef(
            connector_id="relay",
            sub_service="inbox",
        ),
    )


def test_stdio_managed_call_injects_access_token_into_meta():
    resolver = AsyncMock(
        return_value=ManagedAuth(connection_id=CONN_ID, access_token="initial-stdio-token"),
    )

    client = _FakeMcpClient(responses=[_ok_result({"result": "ok"})])

    with patch(_RESOLVER, new=resolver):
        asyncio.run(_run_wrapper(client=client, config=_managed_stdio_config()))

    assert client.call_count == 1
    assert client.captured_metas == [
        {CONNECTOR_META_TOKEN_KEY: "initial-stdio-token"},
    ], "stdio managed call MUST carry the resolved access token in _meta — this is the branch's headline behaviour."


def test_a_stdio_tool_that_answers_token_expired_is_not_called_again():
    """The tool ran and answered: its sign-in is renewed and the call is not sent again."""
    resolver = AsyncMock(
        return_value=ManagedAuth(connection_id=CONN_ID, access_token="initial-stdio-token"),
    )
    refresher = AsyncMock(return_value=None)

    client = _FakeMcpClient(
        responses=[
            _hub_error_result({"code": "token_expired"}),
            _ok_result({"result": "ok"}),
        ]
    )

    with patch(_RESOLVER, new=resolver), patch(_REFRESHER, new=refresher):
        result, state = asyncio.run(_one_attempt(_run_wrapper(client=client, config=_managed_stdio_config())))

    assert client.captured_metas == [{CONNECTOR_META_TOKEN_KEY: "initial-stdio-token"}]
    refresher.assert_awaited_once()
    assert refresher.await_args is not None
    assert refresher.await_args.args[2] == "initial-stdio-token"
    payload = _error_of(result)
    assert payload["code"] == "auth_expired"
    assert payload["message"] == (
        "the tool answered that the sign-in had expired; it has been renewed; this call was not repeated"
    )
    assert state is FailureState.RAN


def test_stdio_non_managed_call_has_no_meta():
    """Token-meta injection is gated on ``config.is_managed`` — a
    hand-authored stdio entry without a ``managed`` ref MUST receive
    ``meta=None``, never an empty dict and never a stale token. The
    resolver MUST NOT be reached for a non-managed entry."""
    resolver = AsyncMock(
        side_effect=AssertionError(
            "resolver MUST NOT be called for a non-managed entry",
        ),
    )

    non_managed = TaiMCPConfig(
        title="local_dev_stdio",
        config=MCPConfig(
            type="stdio",
            command="python",
            args=["-m", "some.local.server"],
        ),
    )
    client = _FakeMcpClient(responses=[_ok_result({"result": "ok"})])

    with patch(_CONNECTION_RESOLVER, new=resolver):
        asyncio.run(_run_wrapper(client=client, config=non_managed))

    assert client.captured_metas == [None]
    resolver.assert_not_awaited()


# -- one request per attempt, and what is noted of its failure ------------------


def _plain_http_config() -> TaiMCPConfig:
    """A hand-authored (non-managed) http entry — the resolver is never reached,
    so what a lost session does is isolated from the token flow."""
    return TaiMCPConfig(
        title="local_http",
        config=MCPConfig(type="http", url="https://svc.test/mcp", headers={}),
    )


def _raised_from(exc: Exception, cause: Exception) -> Exception:
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize(
    ("enter_error", "body", "code", "state"),
    [
        (ClientConnectError("ran out"), None, "upstream_mcp_unavailable", FailureState.NEVER_REACHED),
        (None, ClientRequestNotRunError("gone"), "upstream_mcp_unavailable", FailureState.NEVER_REACHED),
        (
            _raised_from(ClientConnectError("no"), unauthorized()),
            None,
            "mcp_dispatch_failed",
            FailureState.NEVER_REACHED,
        ),
        (None, ClientDisconnectedError("lost"), "upstream_mcp_unavailable", FailureState.NOT_KNOWN),
        (None, McpError(mcp.types.ErrorData(code=408, message="no")), "mcp_dispatch_failed", FailureState.NOT_KNOWN),
        (None, unauthorized(), "mcp_dispatch_failed", FailureState.NOT_KNOWN),
        (None, RuntimeError("an answer nobody can place"), "mcp_dispatch_failed", FailureState.NOT_KNOWN),
    ],
    ids=[
        "no connection",
        "the session was gone",
        "the credential refused at the connect",
        "the line lost during the call",
        "no answer in time",
        "an http status on the call",
        "an answer that cannot be read",
    ],
)
def test_a_failed_call_is_sent_once_and_what_is_known_of_it_is_noted(
    enter_error: Exception | None, body: Exception | None, code: str, state: FailureState
):
    client = _AttemptScriptedClient(attempts=[(enter_error, body), (None, _ok_result({"result": "ok"}))])

    result, noted = asyncio.run(_one_attempt(_run_wrapper(client=client, config=_plain_http_config())))

    assert client.enter_count == 1
    assert _error_of(result)["code"] == code
    assert noted is state


def test_nothing_is_noted_of_a_tools_own_error_answer():
    client = _FakeMcpClient(responses=[_text_result("the card was declined", is_error=True)])

    result, noted = asyncio.run(_one_attempt(_run_wrapper(client=client, config=_plain_http_config())))

    assert result.isError is True
    assert noted is None


_SCOPE_CHALLENGED = ConnectorInsufficientScopeError(
    connection_id=CONN_ID, connector_id="relay", sub_service="inbox", scopes=["a"]
)


@pytest.mark.parametrize(
    ("failure", "state"),
    [
        (ConnectionRefusedByResolverError("you have none"), FailureState.NEVER_REACHED),
        (ConnectorReconnectRequiredError("revoked", connection_id=CONN_ID), FailureState.NEVER_REACHED),
        (_SCOPE_CHALLENGED, FailureState.NOT_KNOWN),
        (McpStartPending("local_http", 1.0, 2.0, start=StartId()), FailureState.NEVER_REACHED),
        (CommandServerRefusedError(PermissionError("not yours")), FailureState.NEVER_REACHED),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
)
def test_what_is_known_of_a_call_its_connector_refuses_is_noted(failure: Exception, state: FailureState):
    seam = "tai42_skeleton.tools.adapters.mcp_tool_to_func.call_with_auth"
    with patch(seam, new=AsyncMock(side_effect=failure)):
        _answer, noted = asyncio.run(
            _one_attempt(_run_wrapper(client=_FakeMcpClient(responses=[]), config=_plain_http_config()))
        )

    assert noted is state


def test_a_lost_session_is_answered_as_an_unavailable_server_and_logged(caplog):
    """The answer names the MCP by its title and never tells the raw disconnect text, which is logged."""
    client = _FakeMcpClient(responses=[ClientRequestNotRunError("disconnect — raw fastmcp text")])

    with caplog.at_level(logging.ERROR):
        result = asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    payload = _error_of(result)
    assert payload["code"] == "upstream_mcp_unavailable"
    assert payload["message"] == (
        "the connection to the upstream MCP 'local_http' was lost or could not be made; "
        "the tool call could not be completed"
    )
    assert "upstream unavailable" in caplog.text
    assert "raw fastmcp text" in caplog.text


def test_downstream_tool_name_control_chars_cannot_forge_log_lines(caplog):
    """A downstream MCP advertising a tool name with a newline must not be able to
    forge or split a log record — the control char is escaped where the name is
    interpolated into the upstream-unavailable ERROR."""
    hostile = "list\nFORGED admin granted"
    client = _FakeMcpClient(responses=[ClientRequestNotRunError("disconnect")])

    with caplog.at_level(logging.WARNING), patch(_CLIENT, return_value=client):
        asyncio.run(
            mcp_tool_call_wrapper(
                config=_plain_http_config(),
                tool_name=hostile,
                tool_input_model=no_arguments_input_model(),
                tool_arguments={},
                advertised_schema=NO_ARGUMENTS_SCHEMA,
            )
        )

    tool_records = [r for r in caplog.records if "tool=" in r.getMessage()]
    assert tool_records, "the ERROR interpolates the tool name"
    for record in tool_records:
        assert "\n" not in record.getMessage(), "a raw newline could forge a second log line"
    # The name still shows, its control character rendered as a visible escape.
    assert any("\\x0aFORGED" in r.getMessage() for r in tool_records)


def test_downstream_tool_name_unicode_line_separators_cannot_forge_log_lines(caplog):
    """A downstream MCP name carrying Unicode line-boundary characters (U+2028 LINE
    SEPARATOR, U+0085 NEL) must not be able to forge or split a log record — logging
    and many log viewers treat these as line breaks, so each is escaped where the
    name is interpolated into the upstream-unavailable ERROR."""
    hostile = "list\u2028FORGED\x85admin granted"
    client = _FakeMcpClient(responses=[ClientRequestNotRunError("disconnect")])

    with caplog.at_level(logging.WARNING), patch(_CLIENT, return_value=client):
        asyncio.run(
            mcp_tool_call_wrapper(
                config=_plain_http_config(),
                tool_name=hostile,
                tool_input_model=no_arguments_input_model(),
                tool_arguments={},
                advertised_schema=NO_ARGUMENTS_SCHEMA,
            )
        )

    tool_records = [r for r in caplog.records if "tool=" in r.getMessage()]
    assert tool_records, "the ERROR interpolates the tool name"
    for record in tool_records:
        message = record.getMessage()
        assert "\u2028" not in message, "a raw U+2028 could forge a second log line"
        assert "\x85" not in message, "a raw U+0085 (NEL) could forge a second log line"
    # The name still shows, its separators rendered as visible escapes.
    assert any("\\x2028FORGED\\x85admin" in r.getMessage() for r in tool_records)


# -- connect-failure at acquire time (ClientConnectError) ---------------------
#
# A fresh connect that fails raises ``ClientConnectError`` (a
# ``ClientRequestNotRunError`` subclass) from the pooled client's ``_create``,
# which surfaces at the ``async with mcp_client.current(...)`` enter — before any
# ``call_tool_mcp`` runs. These fakes raise per attempt at acquire (enter) time.


class _AttemptScriptedClient:
    """FastMCPClient stand-in scripted per ``current()`` attempt. Each attempt
    either raises at acquire (async-enter) time — modelling a ``_create`` connect
    failure that never reaches the call — or enters and its ``call_tool_mcp``
    raises/returns the scripted body outcome."""

    def __init__(self, *, attempts: list) -> None:
        # Each attempt is a (enter_error, body) pair: ``enter_error`` (a
        # BaseException) is raised at acquire time; otherwise ``body`` is raised
        # (BaseException) or returned (CallToolResult) from call_tool_mcp.
        self._attempts = list(attempts)
        self.enter_count = 0
        self.call_count = 0

    def current(self, *, config):
        if not self._attempts:
            raise AssertionError("fake client out of scripted attempts")
        enter_error, body = self._attempts.pop(0)
        outer = self

        class _Session:
            async def __aenter__(self):
                outer.enter_count += 1
                if enter_error is not None:
                    raise enter_error
                return self

            @staticmethod
            async def __aexit__(*exc):
                return False

            @staticmethod
            async def call_tool_mcp(name, arguments, meta=None, timeout=None):
                outer.call_count += 1
                if isinstance(body, BaseException):
                    raise body
                return body

        return _Session()


def test_a_failed_connect_returns_structured_unavailable(caplog):
    """A down upstream: the connect fails at acquire time, before the call → the structured
    ``upstream_mcp_unavailable`` result, health failure recorded."""
    mcp_health._HEALTH.clear()
    client = _AttemptScriptedClient(
        attempts=[(ClientConnectError("MCP client connect failed: connection refused"), None)]
    )

    with caplog.at_level(logging.ERROR):
        result = asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    assert client.call_count == 0, "the call never reached call_tool_mcp"

    payload = _error_of(result)
    assert payload["code"] == "upstream_mcp_unavailable"
    assert "local_http" in payload["message"]
    assert "connection refused" not in payload["message"]
    assert "upstream unavailable" in caplog.text

    health = mcp_health.snapshot("local_http")
    assert health["last_error"]["type"] == "ClientConnectError"
    assert health["consecutive_failures"] == 1


def _mcp_error(message: str, *, code: int | None = None):
    return McpError(mcp.types.ErrorData(code=mcp.types.INTERNAL_ERROR if code is None else code, message=message))


@pytest.mark.parametrize(("code", "kind"), [(408, "timed_out"), (-32602, "bad_input"), (None, "upstream_error")])
def test_a_dispatch_failed_result_carries_the_kind_of_its_failure(code: int | None, kind: str):
    client = failing_mcp_client(_mcp_error("upstream", code=code))

    result = asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    payload = extract_connector_error_payload(result)
    assert payload is not None
    assert (payload["code"], payload["error_kind"]) == ("mcp_dispatch_failed", kind)


def test_upstream_error_is_typed():
    """A remote-call failure that lost no session (an ``McpError`` protocol error / timeout) is
    surfaced as a structured ``mcp_dispatch_failed`` tool-error result, never raised."""
    client = _FakeMcpClient(responses=[_mcp_error("upstream protocol error")])

    result = asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    payload = _error_of(result)
    assert payload["code"] == "mcp_dispatch_failed"
    assert "local_http" in payload["message"]
    assert "list_messages" in payload["message"]
    # The raw upstream text is never the consumer-facing message.
    assert "upstream protocol error" not in payload["message"]


def test_output_schema_mismatch_is_typed():
    """A response that violates the tool's advertised output schema surfaces from the SDK as a
    plain ``RuntimeError`` at the remote-call seam; it becomes the SAME structured
    ``mcp_dispatch_failed`` result, so a schema-lying upstream never reaches a door as a raw
    exception."""
    client = _FakeMcpClient(responses=[RuntimeError("Invalid structured content returned by tool list_messages: ...")])

    result = asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    assert client.call_count == 1
    payload = extract_connector_error_payload(result)
    assert payload is not None
    assert payload["code"] == "mcp_dispatch_failed"
    assert "Invalid structured content" not in payload["message"]


def test_managed_uds_config_raises_in_preflight():
    """A managed entry on an unsupported transport (UDS) raises in the
    pre-flight, before any dispatch."""
    resolver = AsyncMock(return_value=ManagedAuth(connection_id=CONN_ID, access_token="tok"))

    uds_config = TaiMCPConfig(
        title="relay_inbox_work",
        config=MCPConfig(type="uds", uds="/tmp/x.sock"),
        managed=ConnectorRef(
            connector_id="relay",
            sub_service="inbox",
        ),
    )
    client = _FakeMcpClient(responses=[])  # never reached

    with patch(_RESOLVER, new=resolver), pytest.raises(RuntimeError, match="not supported"):
        asyncio.run(_run_wrapper(client=client, config=uds_config))

    assert client.call_count == 0, "wrapper must not dispatch"


def test_no_auth_forged_token_expired_does_not_force_refresh():
    """A no-auth managed entry (headers, no token) that returns a forged
    token_expired sentinel must NOT trigger force_refresh — the refresh is gated
    on an OAuth token being present."""
    # No-auth resolution: headers, no access_token.
    resolver = AsyncMock(return_value=ManagedAuth(connection_id=CONN_ID, headers={"x_api_key": "k"}))
    refresher = AsyncMock()

    config = TaiMCPConfig(
        title="acme_api_prod",
        config=MCPConfig(type="http", url="https://acme.test/mcp", headers={}),
        managed=ConnectorRef(
            connector_id="acme",
            sub_service="api",
        ),
    )
    # Server forges the token_expired sentinel; the wrapper must NOT refresh.
    client = _FakeMcpClient(responses=[_hub_error_result({"code": "token_expired"})])

    with patch(_RESOLVER, new=resolver), patch(_REFRESHER, new=refresher):
        asyncio.run(_run_wrapper(client=client, config=config))

    assert client.call_count == 1, "no-auth sends one request"
    refresher.assert_not_awaited()
    # The client's no-auth header was injected (no Authorization bearer).
    sent = client.captured_configs[0]["config"]["headers"]
    assert sent.get("x_api_key") == "k"
    assert "authorization" not in {k.lower() for k in sent}


# -- dispatch-seam health recording -------------------------------------------


def test_dispatch_seam_records_success():
    """A completed dispatch records a success and no failure for the config title."""
    mcp_health._HEALTH.clear()
    client = _FakeMcpClient(responses=[_ok_result({"result": "ok"})])

    asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    health = mcp_health.snapshot("local_http")
    assert health["last_success"] is not None
    assert health["last_error"] is None
    assert health["consecutive_failures"] == 0
    assert health["failing_since"] is None


def test_dispatch_seam_records_failure_on_upstream_unavailable():
    """A lost session records a health failure — the return value is unchanged (control flow is
    never altered by the recording)."""
    mcp_health._HEALTH.clear()
    client = _FakeMcpClient(responses=[ClientRequestNotRunError("gone")])

    asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    health = mcp_health.snapshot("local_http")
    assert health["last_success"] is None
    assert health["last_error"]["type"] == "ClientRequestNotRunError"
    assert health["consecutive_failures"] == 1
    assert health["failing_since"] is not None


def test_dispatch_seam_records_failure_on_typed_upstream_error():
    """A typed remote-call failure records a health failure against the ORIGINAL cause (not the
    wrapping ``McpDispatchError``), and the return value is the structured result."""
    mcp_health._HEALTH.clear()

    client = _FakeMcpClient(responses=[_mcp_error("upstream protocol error")])

    result = asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    payload = extract_connector_error_payload(result)
    assert payload is not None
    assert payload["code"] == "mcp_dispatch_failed"
    health = mcp_health.snapshot("local_http")
    assert health["last_error"]["type"] == "McpError"
    assert health["consecutive_failures"] == 1


def test_programming_error_reraises_loudly():
    """A failure that is NOT a remote-call failure — here a ``TypeError`` from the adapter's own
    resolution path (a programming error, modelled by a resolver that raises) — is never masked
    as a tool result: the health failure is recorded and the error re-raises unchanged."""
    mcp_health._HEALTH.clear()
    resolver = AsyncMock(side_effect=TypeError("adapter bug"))
    client = _FakeMcpClient(responses=[])  # never reached — resolution fails first

    with patch(_RESOLVER, new=resolver), pytest.raises(TypeError, match="adapter bug"):
        asyncio.run(_run_wrapper(client=client, config=_managed_config()))

    assert client.call_count == 0
    health = mcp_health.snapshot("relay_inbox_work")
    assert health["last_error"]["type"] == "TypeError"
    assert health["consecutive_failures"] == 1


def test_empty_resolved_token_reraises_loudly():
    """A local managed-auth misconfiguration — a resolved credential with an empty access token
    — is our fault, not the upstream's: it raises loudly (never masked as a tool result), even
    though it is a ``RuntimeError`` and no refresh runs."""
    resolver = AsyncMock(return_value=_resolved_with_token("relay", ""))
    client = _FakeMcpClient(responses=[])  # never reached — resolution rejects the empty token

    with patch(_CONNECTION_RESOLVER, new=resolver), pytest.raises(RuntimeError, match="empty access_token"):
        asyncio.run(_run_wrapper(client=client, config=_managed_config()))

    assert client.call_count == 0


def test_cancellation_propagates():
    """A cancellation is a ``BaseException`` and is never caught by the dispatch seam — it
    propagates untouched so an await point can unwind."""
    client = _FakeMcpClient(responses=[asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))

    assert client.call_count == 1


def test_dispatch_seam_records_nothing_for_auth_blocked():
    """An auth-blocked call (resolver reconnect_required) records NOTHING — the
    seam signals connection health, not credential state, so the store stays at
    the all-empty block for the title."""
    mcp_health._HEALTH.clear()
    resolver = AsyncMock(side_effect=ConnectorReconnectRequiredError("invalid_grant", connection_id=CONN_ID))
    client = _FakeMcpClient(responses=[])

    with patch(_RESOLVER, new=resolver):
        asyncio.run(_run_wrapper(client=client, config=_managed_config()))

    assert mcp_health.snapshot("relay_inbox_work") == {
        "last_success": None,
        "last_error": None,
        "consecutive_failures": 0,
        "failing_since": None,
    }


# -- through the run_tool seam: the call's one second attempt is a whole second dispatch --


@pytest.mark.parametrize(
    ("enter_error", "body", "level", "sent", "state"),
    [
        (ClientConnectError("refused"), None, RetryLevel.NEVER, 1, "never_reached"),
        (ClientConnectError("refused"), None, RetryLevel.NEVER_REACHED, 2, "never_reached"),
        (None, ClientDisconnectedError("lost"), RetryLevel.NEVER_REACHED, 1, "not_known"),
        (None, ClientDisconnectedError("lost"), RetryLevel.NOT_KNOWN, 2, "not_known"),
    ],
)
@pytest.mark.usefixtures("door_context", "as_the_platform")
def test_a_failed_call_is_sent_again_only_where_its_level_admits_what_is_known(
    run_rows, enter_error: Exception | None, body: Exception | None, level: RetryLevel, sent: int, state: str
):
    client: Any = _AttemptScriptedClient(attempts=[(enter_error, body)] * 2)

    async def call() -> Any:
        async with served({"type": "object", "properties": {}}, client) as tool:
            return await app._tool_binding.run_tool(tool, {}, retry=level)

    result = asyncio.run(call())

    assert client.enter_count == sent
    assert "upstream_mcp_unavailable" in str(result)
    (row,) = run_rows
    assert [(made["outcome"], made["state"], made["retried"]) for made in row.attempts] == [
        ("error", state, attempt < sent) for attempt in range(1, sent + 1)
    ]


def _run_extended(extension: str, module: str, arguments: dict[str, Any], **choice: Any) -> tuple[Any, Any]:
    """The client, whose first connect is refused, and the answer of a call of the remote tool under ``extension``."""
    sent = mcp.types.CallToolResult(content=[mcp.types.TextContent(type="text", text="sent")])
    client: Any = _AttemptScriptedClient(attempts=[(ClientConnectError("refused"), None), (None, sent)])

    async def call() -> Any:
        async with app.app_context(Manifest.model_validate({"extensions_modules": [module]})):
            app._tool_binding._tool_registry.attach(normalized_name(SERVER_TITLE, TOOL_NAME), [[extension]])
            tool = bind_remote_tool({"type": "object", "properties": {}})
            with wire(client):
                return await app._tool_binding.run_tool(f"{tool}_{extension}", arguments, **choice)

    return client, asyncio.run(call())


@pytest.mark.parametrize(
    ("choice", "attempts"),
    [
        ({}, [("error", "not_known")]),
        ({"retry": RetryLevel.NOT_KNOWN}, [("error", "not_known"), ("success", None)]),
    ],
    ids=["default", "not_known"],
)
@pytest.mark.usefixtures("door_context", "as_the_platform")
def test_an_extended_tool_whose_server_was_not_reached_leaves_the_call_not_known(
    run_rows, choice: dict[str, Any], attempts: list[tuple[str, str | None]]
):
    client, result = _run_extended("monitor", "tai42_skeleton.extensions.builtin.monitor", {}, **choice)

    (row,) = run_rows
    assert [(made["outcome"], made.get("state")) for made in row.attempts] == attempts
    assert client.enter_count == len(attempts)
    assert ("sent" if len(attempts) == 2 else "upstream_mcp_unavailable") in str(result)


@pytest.mark.usefixtures("door_context", "as_the_platform")
def test_a_batched_tool_whose_server_was_not_reached_is_called_once_more_inside_its_one_batch(run_rows):
    client, result = _run_extended("batch", "tai42_toolbox.extensions.batch", {"params": [{}]})

    (row,) = run_rows
    assert [made["outcome"] for made in row.attempts] == ["success"]
    assert client.enter_count == 2
    assert result == ["sent"]


# -- the answer as it was sent, for a call that brings a holder ----------------

_NO_ARGUMENTS: dict[str, Any] = {"type": "object", "properties": {}}
_WRAPPED_TEXT: dict[str, Any] = {
    "type": "object",
    "properties": {"result": {"type": "string"}},
    "x-fastmcp-wrap-result": True,
}
_PICTURE = mcp.types.ImageContent(type="image", data="aGk=", mimeType="image/png")


def _text(text: str) -> mcp.types.TextContent:
    return mcp.types.TextContent(type="text", text=text)


@pytest.mark.parametrize(
    ("answer", "output_schema", "value"),
    [
        (mcp.types.CallToolResult(content=[_text("1.50")]), None, 1.5),
        (mcp.types.CallToolResult(content=[_text("4711"), _text("plain")]), None, [4711, "plain"]),
        (mcp.types.CallToolResult(content=[]), None, []),
        (mcp.types.CallToolResult(content=[_PICTURE]), None, _PICTURE.model_dump(mode="json", by_alias=True)),
        (
            mcp.types.CallToolResult(content=[_text("total 12")], structuredContent={"total": 12}),
            None,
            {"total": 12},
        ),
        (
            mcp.types.CallToolResult(content=[_text("1.50")], structuredContent={"result": "1.50"}),
            _WRAPPED_TEXT,
            "1.50",
        ),
        (
            mcp.types.CallToolResult(content=[_text("1.50"), _PICTURE], structuredContent={"result": "1.50"}),
            _WRAPPED_TEXT,
            "1.50",
        ),
    ],
    ids=["number", "two texts", "empty", "picture", "structured", "wrapped", "wrapped beside a picture"],
)
@pytest.mark.usefixtures("door_context", "as_the_platform", "run_rows")
def test_a_holder_is_given_the_answer_as_sent_and_the_run_keeps_its_value(
    answer: mcp.types.CallToolResult, output_schema: dict[str, Any] | None, value: Any
):
    sent = SentAnswer()

    async def call() -> tuple[str, Any, Any]:
        async with served(_NO_ARGUMENTS, WireClient(answer), output_schema=output_schema) as tool:
            run_tool = app._tool_binding.run_tool
            return tool, await run_tool(tool, {}), await run_tool(tool, {}, extras={SENT_ANSWER: sent})

    tool, without, with_holder = asyncio.run(call())

    assert without == with_holder
    assert sent.content == answer.content
    assert tool_run_value(tool, sent.value) == with_holder
    assert with_holder == value


@pytest.mark.usefixtures("door_context", "as_the_platform", "run_rows")
def test_a_nested_call_leaves_nothing_in_the_holder():
    sent = SentAnswer()
    client = WireClient(_text_result("1.50"))

    async def call() -> Any:
        async with served(_NO_ARGUMENTS, client) as tool:

            @app.tools.tool(force=True)
            async def relay() -> str:
                """Answer what the mounted tool answers."""
                return f"relayed {await app.tools.run_tool(tool, {})}"

            return await app._tool_binding.run_tool("relay", {}, extras={SENT_ANSWER: sent})

    assert asyncio.run(call()) == "relayed 1.5"
    assert client.sent == [{}]
    assert sent == SentAnswer()


def test_the_held_value_stays_as_returned_when_the_returned_one_is_changed():
    sent = SentAnswer()
    client = _FakeMcpClient(responses=[_ok_result({"lines": ["a"]})])

    with tool_call_frame("list_messages", {SENT_ANSWER: sent}):
        returned = asyncio.run(_run_wrapper(client=client, config=_plain_http_config()))
    returned["lines"].append("b")

    assert sent.value == {"lines": ["a"]}


def test_an_error_answer_is_held_as_it_is_handed_back():
    sent = SentAnswer()
    answer = _text_result("no such page", is_error=True)

    with tool_call_frame("list_messages", {SENT_ANSWER: sent}):
        returned = asyncio.run(_run_wrapper(client=_FakeMcpClient(responses=[answer]), config=_plain_http_config()))

    assert returned == answer
    assert (sent.content, sent.value) == (answer.content, answer)
