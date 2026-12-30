"""A channel's route that answers each message with the message's own words."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Final

from tai42_e2e.channel_recordings import recording_route, recording_route_body
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key

#: The tool that answers its payload back, and the start that hands it a message as its payload.
ECHO_TOOL: Final = "e2e_echo"
ECHO_START: Final = "{payload: .message}"


def echo_route_body(
    *, channel: str, runs_as: str, connection_id: str | None = None, our_identity: str | None = None
) -> dict[str, Any]:
    """A route on ``channel`` to the echo tool, its turn run as ``runs_as``; exactly one names its account, as on
    :func:`~tai42_e2e.channel_recordings.recording_route_body`."""
    body = recording_route_body(
        channel=channel,
        target_kind="tool",
        target_name=ECHO_TOOL,
        runs_as=runs_as,
        connection_id=connection_id,
        our_identity=our_identity,
    )
    return {**body, "start_expr": {"content": ECHO_START}}


@asynccontextmanager
async def echo_route(
    api: ApiClient, uniq: Callable[[str], str], *, channel: str, connection_id: str
) -> AsyncIterator[str]:
    """A route of the administrator ``api`` acts as on the account of ``connection_id`` to the echo tool, deleted on
    exit; its name."""
    runs_as, _token = await mint_admin_key(api, uniq)
    async with recording_route(
        api,
        uniq("echo-route").replace("_", "-"),
        channel=channel,
        target_kind="tool",
        target_name=ECHO_TOOL,
        runs_as=runs_as,
        connection_id=connection_id,
        start_expr={"content": ECHO_START},
    ) as name:
        yield name


__all__ = ["ECHO_START", "ECHO_TOOL", "echo_route", "echo_route_body"]
