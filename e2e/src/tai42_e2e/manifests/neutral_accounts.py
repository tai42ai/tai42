"""The neutral accounts providers added to a stack: members fixed by the env, beside the stack's own providers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig

_NEUTRAL_ACCOUNTS_MODULE = "tai42_e2e_fixtures.accounts_provider"
_RIVAL_ACCOUNTS_MODULE = "tai42_e2e_fixtures.rival_accounts_provider"


def with_neutral_accounts(
    base: StackConfig,
    members: Mapping[str, Sequence[str]],
    rival_members: Mapping[str, Sequence[str]] | None = None,
) -> StackConfig:
    """``base`` with the neutral accounts provider owning ``members`` (member id to its principal ids)
    after the stack's own providers, and the rival neutral provider owning ``rival_members`` where given.

    Neither provider logs anyone in; a spec creates their members' principals through the principals door."""
    modules = [*base.manifest["lifecycle_modules"], _NEUTRAL_ACCOUNTS_MODULE]
    providers = [*json.loads(base.env["ACCESS_CONTROL_AUTH_PROVIDERS"]), "neutral-accounts"]
    env = {**base.env, "E2E_NEUTRAL_MEMBERS": json.dumps(members)}
    if rival_members is not None:
        modules.append(_RIVAL_ACCOUNTS_MODULE)
        providers.append("neutral-accounts-rival")
        env["E2E_NEUTRAL_RIVAL_MEMBERS"] = json.dumps(rival_members)
    env["ACCESS_CONTROL_AUTH_PROVIDERS"] = json.dumps(providers)
    return replace(base, manifest={**base.manifest, "lifecycle_modules": modules}, env=env)
