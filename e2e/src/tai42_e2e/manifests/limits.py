"""The per-person settings stack profile."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.auth import build_accounts_stack

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig, StackResources
    from tai42_e2e.variants import Variants

_NEUTRAL_ACCOUNTS_MODULE = "tai42_e2e_fixtures.accounts_provider"

#: The neutral provider's members, by member id: a member of two principals, a member of one, and a
#: member whose one principal the rival provider claims too.
LIMITS_NEUTRAL_MEMBERS = {
    "e2e-lim-two": ["e2e-lim-pa", "e2e-lim-pb"],
    "e2e-lim-one": ["e2e-lim-pc"],
    "e2e-lim-shared": ["e2e-lim-pd"],
}
#: The rival neutral provider's members: one claiming the shared member's principal.
LIMITS_RIVAL_MEMBERS = {"e2e-lim-rival": ["e2e-lim-pd"]}


def build_limits_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The accounts profile with the limits doors mounted and the two neutral accounts providers beside the
    Postgres one — the home of the per-person settings' resolution and administration.

    The neutral providers own the members ``LIMITS_NEUTRAL_MEMBERS`` and ``LIMITS_RIVAL_MEMBERS``
    name, whose principals a spec creates through the principals door; neither logs anyone in.
    Seeded with a root key (``seed_auth=True``)."""
    base = build_accounts_stack(res, variants)
    manifest = {
        **base.manifest,
        "lifecycle_modules": [*base.manifest["lifecycle_modules"], _NEUTRAL_ACCOUNTS_MODULE],
        "routers_modules": [*base.manifest["routers_modules"], "tai42_skeleton.routers.limits"],
    }
    providers = [*json.loads(base.env["ACCESS_CONTROL_AUTH_PROVIDERS"]), "neutral-accounts", "neutral-accounts-rival"]
    env = {
        **base.env,
        "ACCESS_CONTROL_AUTH_PROVIDERS": json.dumps(providers),
        "E2E_NEUTRAL_MEMBERS": json.dumps(LIMITS_NEUTRAL_MEMBERS),
        "E2E_NEUTRAL_RIVAL_MEMBERS": json.dumps(LIMITS_RIVAL_MEMBERS),
    }
    return replace(base, name="limits", manifest=manifest, env=env)
