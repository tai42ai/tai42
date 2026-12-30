"""The structured error of a connector's call: read back from a result's text, and the results built of it."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import cast

import mcp.types
import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.errors import ErrorKind
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_contract.tools import FailureState

from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorAuthExpiredError,
    ConnectorConnectionError,
    ConnectorInsufficientScopeError,
    ConnectorRefreshFailingError,
)
from tai42_skeleton.connectors.structured_errors import (
    CONNECTOR_ERROR_PREFIX,
    extract_connector_error_payload,
    is_token_expired,
    managed_auth_error_result,
    mcp_dispatch_failed_result,
    upstream_mcp_unavailable_result,
)

from .conftest import CID
from .mcp_fakes import call_result

# -- extract_connector_error_payload -----------------------------------------


def test_extract_returns_none_when_not_error():
    assert extract_connector_error_payload(call_result(is_error=False, texts=["x"])) is None


def test_extract_parses_framed_payload():
    payload = json.dumps({"code": "token_expired"})
    result = call_result(is_error=True, texts=[f"{CONNECTOR_ERROR_PREFIX}{payload}"])
    assert extract_connector_error_payload(result) == {"code": "token_expired"}


def test_extract_parses_after_fastmcp_framing():
    payload = json.dumps({"code": "boom"})
    text = f"Error calling tool 'mytool': {CONNECTOR_ERROR_PREFIX}{payload}"
    result = call_result(is_error=True, texts=[text])
    assert extract_connector_error_payload(result) == {"code": "boom"}


def test_extract_rejects_forged_prefix_mid_string():
    payload = json.dumps({"code": "token_expired"})
    # prefix not at an anchored position → not trusted
    result = call_result(is_error=True, texts=[f"user said: {CONNECTOR_ERROR_PREFIX}{payload}"])
    assert extract_connector_error_payload(result) is None


def test_extract_skips_bad_json():
    result = call_result(is_error=True, texts=[f"{CONNECTOR_ERROR_PREFIX}not-json"])
    assert extract_connector_error_payload(result) is None


def test_extract_skips_payload_without_code():
    payload = json.dumps({"detail": "x"})
    result = call_result(is_error=True, texts=[f"{CONNECTOR_ERROR_PREFIX}{payload}"])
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


# -- the results built of a structured error ----------------------------------------------------


def test_the_scope_error_becomes_the_insufficient_scope_result():
    exc = ConnectorInsufficientScopeError(
        connection_id=CID, connector_id="acme", sub_service="mail", scopes=["files:read", "files:write"]
    )
    payload = extract_connector_error_payload(managed_auth_error_result(exc))
    assert payload is not None
    assert payload["code"] == "insufficient_scope"
    assert payload["scopes"] == ["files:read", "files:write"]
    assert payload["connection_id"] == CID
    assert payload["connector_id"] == "acme"
    assert payload["sub_service"] == "mail"
    assert "reconnect" in payload["message"]


def test_a_failing_refresh_becomes_the_refresh_failing_result():
    result = managed_auth_error_result(ConnectorRefreshFailingError("budget spent", connection_id=CID))
    payload = extract_connector_error_payload(result)
    assert payload is not None
    assert payload["code"] == "refresh_failing"
    assert payload["connection_id"] == CID


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (ConnectionRefusedByResolverError("no connection"), "bad_input"),
        (ConnectorConnectionError("reconnect", connection_id=CID), "upstream_error"),
        (
            ConnectorAuthExpiredError(
                connection_id=CID, connector_id="acme", sub_service="mail", state=FailureState.NEVER_REACHED
            ),
            "upstream_error",
        ),
        (
            ConnectorInsufficientScopeError(connection_id=CID, connector_id="acme", sub_service="mail", scopes=["a"]),
            "unauthorized",
        ),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
)
def test_a_managed_auth_error_result_carries_its_errors_kind(exc, kind):
    payload = extract_connector_error_payload(managed_auth_error_result(exc))
    assert payload is not None
    assert payload["error_kind"] == kind


def test_the_unavailable_and_the_dispatch_failed_results_carry_their_kind():
    config = TaiMCPConfig(
        title="acme_mail",
        config=MCPConfig(type="http", url="https://acme.test/mcp/mail"),
        managed=ConnectorRef(connector_id="acme", sub_service="mail"),
    )
    unavailable = extract_connector_error_payload(upstream_mcp_unavailable_result(config))
    failed = extract_connector_error_payload(mcp_dispatch_failed_result(config, "send", ErrorKind.TIMED_OUT))
    assert unavailable is not None
    assert failed is not None
    assert (unavailable["code"], unavailable["error_kind"]) == ("upstream_mcp_unavailable", "unavailable")
    assert (failed["code"], failed["error_kind"]) == ("mcp_dispatch_failed", "timed_out")
