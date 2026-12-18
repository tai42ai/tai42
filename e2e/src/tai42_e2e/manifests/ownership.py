"""The ownership stack: the administrator's existence view and its acts, and an ended principal's act.

Built over the session-routes stack, so an end works on sessions, connections, conversation routes and every
team-thing kind at once: it mounts the ownership chokepoint's door and the limits doors, carries the fixture
plugin's two owned kinds and the probe tools' schedule branch, and holds a member of two principals in the neutral
accounts provider. The ownership completer takes the acts owed a step or a tell every
``OWNERSHIP_COMPLETE_INTERVAL_SECONDS`` under its lock on the stack's Redis, and the existence view answers
``OWNERSHIP_VIEW_PAGE_SIZE`` rows a page. A channel send unanswered within ``OWNERSHIP_DELIVERY_SEND_TIMEOUT_SECONDS``
leaves its reply for a re-drive once the ``OWNERSHIP_DELIVERY_CLAIM_LEASE_SECONDS`` claim lapses, within a case.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from tai42_e2e.manifests.neutral_accounts import with_neutral_accounts, without_accounts_providers
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS, build_session_routes_stack
from tai42_e2e.manifests.tool_entries import _OWNED_KINDS_ENTRY, PROBE_TOOLS_TITLE, _probe_tools_entry

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig, StackResources
    from tai42_e2e.variants import Variants

#: How often the ownership stack's completer takes the acts owed a step or a tell.
OWNERSHIP_COMPLETE_INTERVAL_SECONDS = 2

#: The rows one page of the ownership stack's existence view answers.
OWNERSHIP_VIEW_PAGE_SIZE = 2

#: The bound of one channel send on the ownership stack, the claim on a reply's delivery, and the bound of one answer
#: callback, which stays below that claim.
OWNERSHIP_DELIVERY_SEND_TIMEOUT_SECONDS = 3
OWNERSHIP_DELIVERY_CLAIM_LEASE_SECONDS = 8
OWNERSHIP_DELIVERY_CALLBACK_TIMEOUT_SECONDS = 5

#: The ownership stack's neutral members, by member id: a member of two principals.
OWNERSHIP_MEMBERS = {"e2e-own-two": ["e2e-own-pa", "e2e-own-pb"]}


def build_ownership_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The session-routes stack with the ownership door, the limits routes and the owned kinds.

    Seeded with a root key (``seed_auth=True``); its accounts provider signs people in, and the neutral provider
    holds ``OWNERSHIP_MEMBERS``, whose principals the stack's fixture creates through the principals door at boot."""
    base = build_session_routes_stack(res, variants)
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
            "tai42_skeleton.routers.limits",
        ],
        "tools": [*tools, _OWNED_KINDS_ENTRY],
    }
    env = {
        **base.env,
        "TAI_OWNERSHIP_COMPLETE_INTERVAL_SECONDS": str(OWNERSHIP_COMPLETE_INTERVAL_SECONDS),
        "TAI_OWNERSHIP_VIEW_PAGE_SIZE": str(OWNERSHIP_VIEW_PAGE_SIZE),
        "CONVERSATIONS_DELIVERY_SEND_TIMEOUT_SECONDS": str(OWNERSHIP_DELIVERY_SEND_TIMEOUT_SECONDS),
        "CONVERSATIONS_DELIVERY_CLAIM_LEASE_SECONDS": str(OWNERSHIP_DELIVERY_CLAIM_LEASE_SECONDS),
        "CONVERSATIONS_DELIVERY_CALLBACK_TIMEOUT_SECONDS": str(OWNERSHIP_DELIVERY_CALLBACK_TIMEOUT_SECONDS),
        "E2E_FIXTURE_OWNED_KINDS_PATH": str(Path(res.storage_root).parent / "owned-kinds"),
    }
    return with_neutral_accounts(replace(base, name="ownership", manifest=manifest, env=env), OWNERSHIP_MEMBERS)


def build_ownership_idle_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The ownership stack whose idle sessions sleep within ``SESSIONS_CLOCK_IDLE_SECONDS``, so a next act wakes
    them."""
    base = build_ownership_stack(res, variants)
    env = {**base.env, "TAI_SESSIONS_IDLE_SHUTDOWN_SECONDS": str(SESSIONS_CLOCK_IDLE_SECONDS)}
    return replace(base, name="ownership-idle", env=env)


def build_ownership_no_accounts_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The ownership stack with no accounts provider, so it restarts with access control off: its principals are
    made through the principals door and their keys answered by the identity provider."""
    base = build_ownership_stack(res, variants)
    return without_accounts_providers(replace(base, name="ownership-no-accounts"))


__all__ = [
    "OWNERSHIP_COMPLETE_INTERVAL_SECONDS",
    "OWNERSHIP_DELIVERY_CALLBACK_TIMEOUT_SECONDS",
    "OWNERSHIP_DELIVERY_CLAIM_LEASE_SECONDS",
    "OWNERSHIP_DELIVERY_SEND_TIMEOUT_SECONDS",
    "OWNERSHIP_MEMBERS",
    "OWNERSHIP_VIEW_PAGE_SIZE",
    "build_ownership_idle_stack",
    "build_ownership_no_accounts_stack",
    "build_ownership_stack",
]
