"""What the e2e sets drive a recording channel with: a route on it, a participant's message at its door, and what it
recorded per recipient address."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.recording_channel_names import RECORDING_INBOUND_PATH, recording_key

#: How long an act of a recording channel is waited for.
CHANNEL_ACT_DEADLINE = 30.0


@asynccontextmanager
async def recording_route(
    api: ApiClient,
    name: str,
    *,
    channel: str,
    our_identity: str,
    target_kind: str,
    target_name: str,
    runs_as: str,
) -> AsyncIterator[str]:
    """A route of the caller's on ``channel`` for ``our_identity``, its turn run as ``runs_as``, deleted on exit.

    A route holds its channel's identity alone, so the route is gone before the next one takes the identity."""
    body = {
        "door": f"channel:{channel}",
        "target_kind": target_kind,
        "target_name": target_name,
        "runs_as": runs_as,
        "our_identity": our_identity,
    }
    await api.post(f"/api/conversations/{name}", json=body)
    try:
        yield name
    finally:
        await api.delete(f"/api/conversations/{name}")


async def post_channel_message(
    stack: TaiStack, channel: str, *, our_identity: str, client_address: str, text: str
) -> None:
    """Post a participant's ``text`` from ``client_address`` to ``our_identity`` at ``channel``'s door, taken in."""
    body = {
        "our_identity": our_identity,
        "client_address": client_address,
        "text": text,
        "message_id": uuid.uuid4().hex,
    }
    taken = await stack.api().request_raw("POST", RECORDING_INBOUND_PATH.format(channel=channel), json=body)
    assert taken.status_code == 204, taken.text


def channel_acts(stack: TaiStack, recipient: str, act: str) -> list[dict[str, Any]]:
    """Every ``act`` the recording channel recorded for ``recipient`` so far, oldest first."""
    return [record for record in decoded_records(stack, recording_key(recipient)) if record["act"] == act]


async def wait_channel_acts(
    stack: TaiStack, recipient: str, act: str, *, count: int = 1, deadline: float = CHANNEL_ACT_DEADLINE
) -> list[dict[str, Any]]:
    """Every ``act`` recorded for ``recipient``, oldest first, once at least ``count`` are."""

    async def recorded() -> list[dict[str, Any]] | None:
        acts = channel_acts(stack, recipient, act)
        return acts if len(acts) >= count else None

    return await wait_for_async(
        recorded, deadline=deadline, message=f"fewer than {count} {act} acts recorded for {recipient}"
    )


__all__ = [
    "CHANNEL_ACT_DEADLINE",
    "channel_acts",
    "post_channel_message",
    "recording_route",
    "wait_channel_acts",
]
