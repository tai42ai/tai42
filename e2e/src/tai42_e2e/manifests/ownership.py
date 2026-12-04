"""The ownership stack: the administrator's existence view and its acts, and an ended principal's act.

Built over the sessions take-over stack, so an end works on sessions, connections and every team-thing kind at
once: it mounts the ownership chokepoint's door, the conversation routes and the limits doors, carries the fixture
plugin's two owned kinds and the probe tools' schedule branch, and holds a member of two principals in the neutral
accounts provider. The ownership completer takes the acts owed a step or a tell every
``OWNERSHIP_COMPLETE_INTERVAL_SECONDS`` under its lock on the stack's Redis, and the existence view answers
``OWNERSHIP_VIEW_PAGE_SIZE`` rows a page.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from tai42_e2e.manifests.neutral_accounts import with_neutral_accounts
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS, build_sessions_takeover_stack
from tai42_e2e.manifests.tool_entries import _OWNED_KINDS_ENTRY, PROBE_TOOLS_TITLE, _probe_tools_entry

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig, StackResources
    from tai42_e2e.variants import Variants

#: How often the ownership stack's completer takes the acts owed a step or a tell.
OWNERSHIP_COMPLETE_INTERVAL_SECONDS = 2

#: The rows one page of the ownership stack's existence view answers.
OWNERSHIP_VIEW_PAGE_SIZE = 2

#: The ownership stack's neutral members, by member id: a member of two principals.
OWNERSHIP_MEMBERS = {"e2e-own-two": ["e2e-own-pa", "e2e-own-pb"]}


def build_ownership_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions take-over stack with the ownership door, the conversation and limits routes and the owned kinds.

    Seeded with a root key (``seed_auth=True``); its accounts provider signs people in, and the neutral provider
    holds ``OWNERSHIP_MEMBERS``, whose principals a spec creates through the principals door."""
    base = build_sessions_takeover_stack(res, variants)
    tools = [
        _probe_tools_entry(with_backend_branches=True, with_schedule_branch=True)
        if entry.get("title") == PROBE_TOOLS_TITLE
        else entry
        for entry in base.manifest["tools"]
    ]
    manifest = {
        **base.manifest,
        "routers_modules": [
            *base.manifest["routers_modules"],
            "tai42_skeleton.routers.ownership",
            "tai42_skeleton.routers.conversations",
            "tai42_skeleton.routers.limits",
        ],
        "tools": [*tools, _OWNED_KINDS_ENTRY],
    }
    env = {
        **base.env,
        "TAI_OWNERSHIP_COMPLETE_INTERVAL_SECONDS": str(OWNERSHIP_COMPLETE_INTERVAL_SECONDS),
        "TAI_OWNERSHIP_VIEW_PAGE_SIZE": str(OWNERSHIP_VIEW_PAGE_SIZE),
        "TAI_OWNERSHIP_COMPLETE_REDIS_URL": res.redis_url,
        "CONVERSATIONS_REDIS_URL": res.redis_url,
        "CONVERSATIONS_PREFIX": f"{res.bus_namespace}:conversations",
        "E2E_FIXTURE_OWNED_KINDS_PATH": str(Path(res.storage_root).parent / "owned-kinds"),
    }
    return with_neutral_accounts(replace(base, name="ownership", manifest=manifest, env=env), OWNERSHIP_MEMBERS)


def build_ownership_idle_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The ownership stack whose idle sessions sleep within ``SESSIONS_CLOCK_IDLE_SECONDS``, so a next act wakes them
    through a build."""
    base = build_ownership_stack(res, variants)
    env = {**base.env, "TAI_SESSIONS_IDLE_SHUTDOWN_SECONDS": str(SESSIONS_CLOCK_IDLE_SECONDS)}
    return replace(base, name="ownership-idle", env=env)


__all__ = [
    "OWNERSHIP_COMPLETE_INTERVAL_SECONDS",
    "OWNERSHIP_MEMBERS",
    "OWNERSHIP_VIEW_PAGE_SIZE",
    "build_ownership_idle_stack",
    "build_ownership_stack",
]
