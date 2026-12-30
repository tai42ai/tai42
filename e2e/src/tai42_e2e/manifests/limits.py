"""The per-person settings stack profile."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.agent_templates import with_fake_kinds
from tai42_e2e.manifests.auth import build_accounts_stack
from tai42_e2e.manifests.neutral_accounts import with_neutral_accounts
from tai42_e2e.manifests.sessions import SANDBOX_FAKE_MODULE, SESSIONS_NETWORK_CEILING

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig, StackResources
    from tai42_e2e.variants import Variants

#: The neutral provider's members, by member id: a member of two principals, a member of one, and a
#: member whose one principal the rival provider claims too.
LIMITS_NEUTRAL_MEMBERS = {
    "e2e-lim-two": ["e2e-lim-pa", "e2e-lim-pb"],
    "e2e-lim-one": ["e2e-lim-pc"],
    "e2e-lim-shared": ["e2e-lim-pd"],
}
#: The rival neutral provider's members: one claiming the shared member's principal.
LIMITS_RIVAL_MEMBERS = {"e2e-lim-rival": ["e2e-lim-pd"]}

#: The images a template's environment may name on the per-person settings stack.
LIMITS_SANDBOX_IMAGES = ["registry.example/acme/base:1"]


def build_limits_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The accounts profile with the limits doors mounted and the two neutral accounts providers beside the
    Postgres one — the home of the per-person settings' resolution and administration.

    The neutral providers own the members ``LIMITS_NEUTRAL_MEMBERS`` and ``LIMITS_RIVAL_MEMBERS``
    name, whose principals a spec creates through the principals door; neither logs anyone in. The
    agents family and the fake kinds are installed, so a template's create meets its seam's count, and
    the sessions family over the fake sandbox provider, so a session's open meets the open seam, and
    the sandbox profiles' doors, so a template names one a spec makes. The images a template may name are
    ``LIMITS_SANDBOX_IMAGES``. Seeded with a root key (``seed_auth=True``)."""
    base = build_accounts_stack(res, variants)
    manifest = with_fake_kinds(
        {
            **base.manifest,
            "routers_modules": [
                *base.manifest["routers_modules"],
                "tai42_skeleton.routers.limits",
                "tai42_skeleton.routers.agents",
                "tai42_skeleton.routers.sessions",
                "tai42_skeleton.routers.sandbox_profiles",
            ],
            "sandbox_module": SANDBOX_FAKE_MODULE,
        },
        res.idp_base_url,
    )
    env = {
        **base.env,
        "TAI_MCP_SANDBOX_EGRESS": SESSIONS_NETWORK_CEILING,
        "TAI_SANDBOX_IMAGES": json.dumps(LIMITS_SANDBOX_IMAGES),
    }
    return with_neutral_accounts(
        replace(base, name="limits", manifest=manifest, env=env), LIMITS_NEUTRAL_MEMBERS, LIMITS_RIVAL_MEMBERS
    )
