"""The door table the set reads its stacks against, and the reads every test of the set shares.

A bare-name sibling module (the suite's convention). The names are the core's doors: every
``/api/*`` family, the doors outside ``/api/*``, the record doors, the continuation and the
system door. A channel's door is ``channel:<name>`` for each channel a stack registers, and a
plugin's door ``plugin:<namespace>/<name>`` (``:public`` beside it where its routes declare no
principal).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

# Every door the core declares on a stack that mounts every router module.
CORE_DOORS = frozenset(
    {
        "api:agents",
        "api:auth",
        "api:backend",
        "api:backup",
        "api:channels",
        "api:checkpoints",
        "api:config",
        "api:connections",
        "api:conversations",
        "api:conversations-messages",
        "api:doors",
        "api:extensions",
        "api:hooks",
        "api:interactions",
        "api:keys",
        "api:login",
        "api:manifest",
        "api:marketplace",
        "api:member-actions",
        "api:members",
        "api:notifications",
        "api:observability",
        "api:plugins",
        "api:presets",
        "api:principals",
        "api:resources",
        "api:runs",
        "api:sandbox",
        "api:schedules",
        "api:sessions",
        "api:setup",
        "api:states",
        "api:storage",
        "api:sub-mcp",
        "api:system-kinds",
        "api:templates",
        "api:tool-extensions",
        "api:tool-meta",
        "api:tools",
        "api:trigger-links",
        "client-identity",
        "continuation",
        "engine",
        "health",
        "hook",
        "mcp",
        "metrics",
        "schedule",
        "studio",
        "sub-mcp",
        "system",
        "trigger-link",
        "well-known",
    }
)

# The doors whose run starts with an operation no door of this platform serves yet.
UNSERVED_DOORS = frozenset({"api:model-call"})

# The core doors that run a tool: the model call starts on each beside the tool run.
CORE_TOOL_DOORS = frozenset(
    {"api:tools", "mcp", "sub-mcp", "api:conversations-messages", "schedule", "hook", "trigger-link", "continuation"}
)

# The management doors whose request dispatches a backend tool.
MANAGEMENT_DOORS = frozenset(
    {
        "api:schedules",
        "api:backup",
        "api:presets",
        "api:states",
        "api:templates",
        "api:storage",
        "api:manifest",
        "api:config",
        "api:marketplace",
    }
)

# The first-party plugins' own doors, declared by their installed distributions.
FIRST_PARTY_PLUGIN_DOORS = frozenset(
    {
        "plugin:tai42/accounts-postgres",
        "plugin:tai42/accounts-postgres:public",
        "plugin:tai42/channel-web",
        "plugin:tai42/channel-whatsapp",
    }
)

# The first-party channel plugins' registered channel names.
FIRST_PARTY_CHANNELS = frozenset({"slack", "telegram", "twilio", "web", "whatsapp"})

# A whole-second schedule interval: a scheduler re-arms on integer seconds.
SCHEDULE_INTERVAL_SECONDS = 2


def slug(uniq: Callable[[str], str], prefix: str) -> str:
    """A unique name usable where a route, topic, identity or mount name is: no ``_``."""
    return uniq(prefix).replace("_", "-")


def state_record_path(state: str, subject: dict[str, str]) -> str:
    """The record door of ``subject`` on ``state``, each segment one percent-encoded path segment."""
    parts = [state, subject["target_kind"], subject["target_name"], subject["kind"], subject["key"]]
    return "/api/states/{}/records/{}/{}/{}/{}".format(*(quote(part, safe="") for part in parts))


def channel_door(name: str) -> str:
    """The door a channel registered under ``name`` declares."""
    return f"channel:{name}"


async def served_doors(api: ApiClient) -> dict[str, dict[str, Any]]:
    """Every declaration ``GET /api/doors`` serves, keyed by its name."""
    listing = await api.get("/api/doors")
    return {row["name"]: row for row in listing["doors"]}


async def registered_channels(api: ApiClient) -> set[str]:
    """The names of every channel the stack registers, read from ``GET /api/channels``."""
    listing = await api.get("/api/channels")
    return {row["name"] for row in listing["channels"]}


def record_key_expr(key: str) -> str:
    """The ``start_expr`` that hands a turn's probe the record key it records under."""
    return f'{{record_key: "{key}"}}'


async def create_tool_route(
    api: ApiClient,
    route_name: str,
    *,
    door: str,
    tool: str,
    start_expr: str,
    reply_expr: str,
    our_identity: str | None,
    runs_as: str | None = None,
) -> None:
    """Create a conversation route on ``door`` whose turn dispatches ``tool``.

    ``our_identity`` is a channel door's sending identity; an API door's route takes none and, with
    no callback, is read back at its poll door. ``runs_as`` is the key the turn runs as, which a
    stack with access control on requires and one with it off refuses.
    """
    body: dict[str, Any] = {
        "door": door,
        "target_kind": "tool",
        "target_name": tool,
        "start_expr": {"content": start_expr},
        "reply_expr": {"content": reply_expr},
    }
    if our_identity is not None:
        body["our_identity"] = our_identity
    if runs_as is not None:
        body["runs_as"] = runs_as
    created = await api.post(f"/api/conversations/{route_name}", json=body)
    assert created["created"] is True, created


async def send_stub_inbound(stack: TaiStack, uniq: Callable[[str], str], our_identity: str) -> str:
    """Accept one inbound on the stub channel through the SUT-side probe; return its message id.

    The stub channel mounts no inbound route, so the probe drives the same accept seam a channel
    plugin's inbound route calls, authenticated as the stack's own token.
    """
    async with stack.mcp(auth=stack.auth_token) as mcp:
        result = await mcp.call_tool(
            "e2e_channel_inbound",
            {
                "channel": "stub",
                "our_identity": our_identity,
                "client_address": slug(uniq, "door-client"),
                "provider_message_id": slug(uniq, "door-pmid"),
                "text": uniq("door-text"),
            },
        )
    assert not result.is_error, result
    return result.data["message_id"]


async def wait_probe_records(stack: TaiStack, key: str, *, deadline: float = 30.0) -> list[dict[str, Any]]:
    """The JSON entries a probe tool RPUSHed onto ``e2e:rec:{key}``, once at least one landed."""

    async def landed() -> list[dict[str, Any]] | None:
        entries = [json.loads(raw) for raw in stack.records(key)]
        return entries or None

    return await wait_for_async(landed, deadline=deadline, message=f"no probe record landed under {key!r}")
