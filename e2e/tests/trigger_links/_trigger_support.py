"""Shared arrange/observe helpers for the trigger-link journey suite.

The observation seam is the ``e2e_record`` side effect read back off Redis via
``stack.records(...)`` (a trigger fire is a fire-and-forget ``BackgroundTask`` with
no return channel), polled without a sleep. Every miss at the resolver door answers
the SAME uniform 404 body, so the helpers surface both the message and the raw
bytes for the byte-equality pin."""

from __future__ import annotations

from typing import Any

from tai42_e2e import wait_for
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.probe_records import record_values
from tai42_e2e.stack import TaiStack

# The single uniform door miss the resolver answers for EVERY cause (unknown /
# expired / revoked / tombstoned / verifier-bound). The wire body is byte-identical
# across causes; the server log distinguishes them by hash prefix, the wire never does.
MISS_MESSAGE = "unknown or expired trigger link"


def no_auth(stack: TaiStack, port: int | None = None) -> ApiClient:
    """A client carrying NO Authorization header — the public resolver / boundary
    caller. The resolver route is reachable unauthenticated; the CRUD routes deny it."""
    return ApiClient(stack.origin(port or stack.port_a))


async def register_record_hook(
    admin: ApiClient,
    topic: str,
    *,
    name: str,
    runs_as: str,
    tool_kwargs: dict[str, Any] | None = None,
    start_expr: str | None = None,
) -> None:
    """Register an ``e2e_record`` hook on ``topic`` — the recording tool whose Redis
    side effect the suite observes. A ``start_expr`` maps the scan payload into the tool
    input (without one the scan payload never reaches the tool). ``runs_as`` is
    the key user_id the fire runs as; the admin caller may bind any existing key."""
    body: dict[str, Any] = {
        "name": name,
        "topic": topic,
        "target_kind": "tool",
        "target_name": "e2e_record",
        "tool_kwargs": tool_kwargs or {},
        "runs_as": runs_as,
    }
    if start_expr is not None:
        body["start_expr"] = {"content": start_expr}
    await admin.post("/api/hooks", json=body)


async def mint_link(
    admin: ApiClient,
    topic: str,
    *,
    runs_as: str,
    name: str | None = None,
    ttl_seconds: int | None = None,
    tool_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Mint a trigger link and return its carrier ``{name, trigger_path, token,
    topic, expires_at}`` — the ONLY place the raw token appears. ``ttl_seconds`` is
    the creator's explicit choice (``None`` permanent, positive timed). ``runs_as``
    is the key user_id a fire runs as; the admin caller may bind any existing key."""
    body: dict[str, Any] = {"topic": topic, "ttl_seconds": ttl_seconds, "runs_as": runs_as}
    if name is not None:
        body["name"] = name
    if tool_kwargs is not None:
        body["tool_kwargs"] = tool_kwargs
    return await admin.post("/api/hooks/trigger-links", json=body)


def wait_records(stack: TaiStack, key: str, *, count: int, deadline: float = 10.0) -> list[str]:
    """Poll the ``e2e_record`` channel until at least ``count`` values are present,
    then return them — the no-sleep way to observe a background trigger fire."""

    def enough() -> list[str] | None:
        values = record_values(stack, key)
        return values if len(values) >= count else None

    return wait_for(enough, deadline=deadline, message=f"expected >= {count} record(s) under {key!r}")
