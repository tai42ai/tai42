"""Harness self-test for the api conversation route body: the contract's door, and ``runs_as`` sent only when given."""

from __future__ import annotations

from tai42_contract.conversations.routes import API_CONVERSATIONS_MESSAGES_DOOR_NAME

from tai42_e2e.api_routes import api_route_body


def test_a_route_with_a_runs_as_key_carries_it() -> None:
    assert api_route_body("tool", "echo", "key-1") == {
        "door": API_CONVERSATIONS_MESSAGES_DOOR_NAME,
        "target_kind": "tool",
        "target_name": "echo",
        "runs_as": "key-1",
    }


def test_a_route_with_no_runs_as_sends_none() -> None:
    assert "runs_as" not in api_route_body("tool", "echo", None)
