"""What a case reads of a recording channel and routes on it: the one settle it was told, however often, and none of
two that differ; a route naming its account by one of the two ways."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_e2e.channel_recordings import recording_route_body, wait_channel_settle
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.recording_channel_names import recording_key

pytestmark = pytest.mark.needs("no-stack")

_RECIPIENT = "alice"
_DELIVER = {"act": "deliver", "interaction_id": "ask-1"}
_WITHDRAWN = {
    "act": "settle",
    "interaction_id": "ask-1",
    "recipient": _RECIPIENT,
    "timeout_at": "2030-01-01T00:00:00+00:00",
    "end": "withdrawn",
}


def _stack(*acts: dict[str, Any]) -> TaiStack:
    """A stack whose recording channel recorded ``acts`` for the recipient."""
    recorded = {recording_key(_RECIPIENT): [json.dumps(act) for act in acts]}
    return cast(TaiStack, SimpleNamespace(records=recorded.__getitem__))


@pytest.mark.parametrize("times", [1, 2])
async def test_a_settle_told_once_or_again_is_the_one_settle(times: int) -> None:
    assert await wait_channel_settle(_stack(_DELIVER, *[_WITHDRAWN] * times), _RECIPIENT) == _WITHDRAWN


@pytest.mark.parametrize("field", ["interaction_id", "timeout_at", "end"])
async def test_a_settle_that_differs_from_the_first_fails(field: str) -> None:
    stack = _stack(_DELIVER, _WITHDRAWN, {**_WITHDRAWN, field: "another"})
    with pytest.raises(AssertionError, match="alice was told different settles"):
        await wait_channel_settle(stack, _RECIPIENT)


@pytest.mark.parametrize("account", [{"our_identity": "desk"}, {"connection_id": "connection-1"}])
def test_a_route_names_its_account_by_the_one_given(account: dict[str, str]) -> None:
    body = recording_route_body(
        channel="recording", target_kind="tool", target_name="echo", runs_as="alice-key", **account
    )
    assert {key: body[key] for key in ("our_identity", "connection_id") if key in body} == account


@pytest.mark.parametrize("accounts", [{}, {"our_identity": "desk", "connection_id": "connection-1"}])
def test_a_route_naming_no_account_or_two_is_refused(accounts: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="our_identity or by connection_id"):
        recording_route_body(
            channel="recording", target_kind="tool", target_name="echo", runs_as="alice-key", **accounts
        )
