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


def recording_route_body(
    *,
    channel: str,
    target_kind: str,
    target_name: str,
    runs_as: str,
    our_identity: str | None = None,
    connection_id: str | None = None,
) -> dict[str, Any]:
    """A route on ``channel`` to ``target_name``, its turn run as ``runs_as``.

    Exactly one names the route's account: ``connection_id`` on a channel with a connector, ``our_identity`` on any
    other."""
    if (our_identity is None) == (connection_id is None):
        raise ValueError("a route names its account by our_identity or by connection_id")
    account = {"our_identity": our_identity} if connection_id is None else {"connection_id": connection_id}
    return {
        "door": f"channel:{channel}",
        "target_kind": target_kind,
        "target_name": target_name,
        "runs_as": runs_as,
        **account,
    }


@asynccontextmanager
async def recording_route(
    api: ApiClient,
    name: str,
    *,
    channel: str,
    target_kind: str,
    target_name: str,
    runs_as: str,
    our_identity: str | None = None,
    connection_id: str | None = None,
    **fields: Any,
) -> AsyncIterator[str]:
    """A route of the caller's on ``channel`` (:func:`recording_route_body`), with the route's other ``fields``,
    deleted on exit.

    A route holds its channel's identity alone, so the route is gone before the next one takes the identity."""
    body = recording_route_body(
        channel=channel,
        target_kind=target_kind,
        target_name=target_name,
        runs_as=runs_as,
        our_identity=our_identity,
        connection_id=connection_id,
    )
    await api.post(f"/api/conversations/{name}", json={**body, **fields})
    try:
        yield name
    finally:
        await api.delete(f"/api/conversations/{name}")


async def post_channel_message(
    stack: TaiStack,
    channel: str,
    *,
    our_identity: str,
    client_address: str,
    text: str,
    attachments: list[dict[str, str]] | None = None,
) -> None:
    """Post a participant's ``text``, with its ``attachments``, from ``client_address`` to ``our_identity`` at
    ``channel``'s door, taken in."""
    body = {
        "our_identity": our_identity,
        "client_address": client_address,
        "text": text,
        "message_id": uuid.uuid4().hex,
        "attachments": attachments,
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


async def wait_channel_settle(stack: TaiStack, recipient: str) -> dict[str, Any]:
    """The ``settle`` recorded for ``recipient``, once there is one.

    A channel is told an ask's end at least once, so a repeat is the same ``settle`` again; one that differs fails."""
    settles = await wait_channel_acts(stack, recipient, "settle")
    assert all(settle == settles[0] for settle in settles), f"{recipient} was told different settles: {settles}"
    return settles[0]


__all__ = [
    "CHANNEL_ACT_DEADLINE",
    "channel_acts",
    "post_channel_message",
    "recording_route",
    "recording_route_body",
    "wait_channel_acts",
    "wait_channel_settle",
]
