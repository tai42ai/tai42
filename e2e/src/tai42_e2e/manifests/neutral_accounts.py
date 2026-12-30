"""A stack's accounts providers: the Postgres one added, so people sign in; the neutral ones added, members fixed by
the env, beside the stack's own providers; or every one dropped."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig

_NEUTRAL_ACCOUNTS_MODULE = "tai42_e2e_fixtures.accounts_provider"
_RIVAL_ACCOUNTS_MODULE = "tai42_e2e_fixtures.rival_accounts_provider"
_POSTGRES_ACCOUNTS_MODULE = "tai42_accounts_postgres"
_NEUTRAL_MEMBERS_ENV = "E2E_NEUTRAL_MEMBERS"
_RIVAL_MEMBERS_ENV = "E2E_NEUTRAL_RIVAL_MEMBERS"

#: Every accounts provider a stack may register: its lifecycle module and its provider name.
_ACCOUNTS_PROVIDERS = {
    _NEUTRAL_ACCOUNTS_MODULE: "neutral-accounts",
    _RIVAL_ACCOUNTS_MODULE: "neutral-accounts-rival",
    _POSTGRES_ACCOUNTS_MODULE: "accounts-postgres",
}

#: The routers a person is invited, signed in and administered through.
_SIGN_IN_ROUTERS = [
    "tai42_skeleton.routers.login",
    "tai42_skeleton.routers.principals",
    "tai42_skeleton.routers.members",
    "tai42_skeleton.routers.member_actions",
    f"{_POSTGRES_ACCOUNTS_MODULE}.routes_login",
    f"{_POSTGRES_ACCOUNTS_MODULE}.routes_users",
]


def with_accounts_sign_in(base: StackConfig) -> StackConfig:
    """``base``, access control on, with the Postgres accounts provider and the routers its people sign in through.

    The provider resolves ahead of the stack's own: it claims its own session tokens and leaves every other
    credential to the next."""
    manifest = {
        **base.manifest,
        "lifecycle_modules": [*base.manifest["lifecycle_modules"], _POSTGRES_ACCOUNTS_MODULE],
        "routers_modules": list(dict.fromkeys([*base.manifest.get("routers_modules", []), *_SIGN_IN_ROUTERS])),
    }
    providers = [_ACCOUNTS_PROVIDERS[_POSTGRES_ACCOUNTS_MODULE], *json.loads(base.env["ACCESS_CONTROL_AUTH_PROVIDERS"])]
    return replace(base, manifest=manifest, env={**base.env, "ACCESS_CONTROL_AUTH_PROVIDERS": json.dumps(providers)})


def with_neutral_accounts(
    base: StackConfig,
    members: Mapping[str, Sequence[str]],
    rival_members: Mapping[str, Sequence[str]] | None = None,
) -> StackConfig:
    """``base`` with the neutral accounts provider owning ``members`` (member id to its principal ids)
    after the stack's own providers, and the rival neutral provider owning ``rival_members`` where given.

    Neither provider logs anyone in or creates a principal: their members' principals are created through the
    principals door."""
    modules = [*base.manifest["lifecycle_modules"], _NEUTRAL_ACCOUNTS_MODULE]
    providers = [*json.loads(base.env["ACCESS_CONTROL_AUTH_PROVIDERS"]), _ACCOUNTS_PROVIDERS[_NEUTRAL_ACCOUNTS_MODULE]]
    env = {**base.env, _NEUTRAL_MEMBERS_ENV: json.dumps(members)}
    if rival_members is not None:
        modules.append(_RIVAL_ACCOUNTS_MODULE)
        providers.append(_ACCOUNTS_PROVIDERS[_RIVAL_ACCOUNTS_MODULE])
        env[_RIVAL_MEMBERS_ENV] = json.dumps(rival_members)
    env["ACCESS_CONTROL_AUTH_PROVIDERS"] = json.dumps(providers)
    return replace(base, manifest={**base.manifest, "lifecycle_modules": modules}, env=env)


def without_accounts_providers(base: StackConfig) -> StackConfig:
    """``base`` with no accounts provider: their lifecycle modules, the Postgres provider's routers, their provider
    names and the neutral members dropped, so the stack boots with access control off too."""
    manifest = {
        **base.manifest,
        "lifecycle_modules": [m for m in base.manifest["lifecycle_modules"] if m not in _ACCOUNTS_PROVIDERS],
        "routers_modules": [
            m for m in base.manifest["routers_modules"] if not m.startswith(f"{_POSTGRES_ACCOUNTS_MODULE}.")
        ],
    }
    providers = [
        name
        for name in json.loads(base.env["ACCESS_CONTROL_AUTH_PROVIDERS"])
        if name not in _ACCOUNTS_PROVIDERS.values()
    ]
    env = {key: value for key, value in base.env.items() if key not in (_NEUTRAL_MEMBERS_ENV, _RIVAL_MEMBERS_ENV)}
    env["ACCESS_CONTROL_AUTH_PROVIDERS"] = json.dumps(providers)
    return replace(base, manifest=manifest, env=env)
