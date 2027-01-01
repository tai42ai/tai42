"""Anchored ``CONNECTOR_ERROR_PREFIX`` scan.

A managed tool that echoes user-controlled input into its error text must not
plant ``tai-hub-err:{"code":"token_expired"}`` and trigger a phantom force-
refresh + retry from the adapter: the prefix counts only at position 0 (bare
hub framing) or immediately after fastmcp's ``Error calling tool '<name>': ``
prefix (the only framing fastmcp emits around hub errors).
"""

from __future__ import annotations

import json

import mcp.types
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.app.instance  # noqa: F401 — bind app
from tai42_skeleton.connectors.structured_errors import (
    CONNECTOR_ERROR_PREFIX,
    extract_connector_error_payload,
)


def _result(text: str) -> mcp.types.CallToolResult:
    return mcp.types.CallToolResult(
        content=[mcp.types.TextContent(type="text", text=text)],
        isError=True,
    )


def _payload(code: str = "token_expired") -> str:
    return json.dumps({"code": code})


# -- accepted framings --------------------------------------------------------


def test_bare_prefix_at_start_matches():
    text = f"{CONNECTOR_ERROR_PREFIX}{_payload()}"
    out = extract_connector_error_payload(_result(text))
    assert out is not None
    assert out["code"] == "token_expired"


def test_fastmcp_framing_matches():
    text = f"Error calling tool 'list_messages': {CONNECTOR_ERROR_PREFIX}{_payload()}"
    out = extract_connector_error_payload(_result(text))
    assert out is not None
    assert out["code"] == "token_expired"


# -- echo-attack rejections ---------------------------------------------------


def test_user_echo_inside_message_does_not_match():
    """A managed tool that mirrors user input back into the error text
    cannot trigger the retry path: the prefix appears mid-string, not
    at the start of the content block and not after fastmcp's framing."""
    text = f"User said: '{CONNECTOR_ERROR_PREFIX}{_payload()}' — request rejected."
    assert extract_connector_error_payload(_result(text)) is None


def test_leading_whitespace_blocks_match():
    """The regex anchors with ``^`` (no re.MULTILINE) so a leading
    space disqualifies the match. fastmcp does not emit leading
    whitespace; anything that does is not the framing we trust."""
    text = f" {CONNECTOR_ERROR_PREFIX}{_payload()}"
    assert extract_connector_error_payload(_result(text)) is None


def test_lookalike_framing_with_different_tool_quote_char_does_not_match():
    """The framing regex requires single quotes around the tool name.
    A managed tool that echoed a double-quoted lookalike like
    ``Error calling tool "x": tai-hub-err:{...}`` MUST NOT match."""
    text = f'Error calling tool "x": {CONNECTOR_ERROR_PREFIX}{_payload()}'
    assert extract_connector_error_payload(_result(text)) is None


# -- the prefix in force ------------------------------------------------------


def test_an_error_is_recognised_by_the_prefix_as_it_is_set_now(monkeypatch):
    before = _result(f"{CONNECTOR_ERROR_PREFIX}{_payload()}")
    assert extract_connector_error_payload(before) is not None
    monkeypatch.setenv("CONNECTORS_ERROR_PREFIX", "other-err:")
    reset_all_settings()
    assert extract_connector_error_payload(_result(f"other-err:{_payload()}")) is not None
    assert extract_connector_error_payload(before) is None
