"""The door-registry stack profiles."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from tai42_e2e.manifests.auth import build_accounts_stack
from tai42_e2e.manifests.channels import _web_channel_env
from tai42_e2e.manifests.feature_env import (
    PUBLIC_BASE_URL,
    STUB_CHANNEL_MODULE,
    _base_env,
    _memory_checkpoint_env,
)
from tai42_e2e.manifests.neutral_accounts import with_accounts_sign_in
from tai42_e2e.manifests.tool_entries import (
    _EXTENSION_MODULES,
    _INTERACTIONS_ENTRY,
    _OWNED_KINDS_ENTRY,
    _PROJECTED_API_TOOLS,
    _STATES_TOOLS_ENTRY,
    _probe_tools_entry,
)
from tai42_e2e.topology import StackConfig, StackResources, Topology

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

_ACCOUNTS_LOGIN_ROUTES = "tai42_accounts_postgres.routes_login"
_WEB_CHANNEL_MODULE = "tai42_channel_web.register"


def build_doors_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS + backend + scheduler, access control OFF, on the DEFAULT router set — the home of
    the door registry's served declarations and of what each door deposits.

    ``default_routers="all"`` mounts every router module the skeleton ships, so every core door
    is declared; the deliver-only stub channel module declares its channels' doors. The probe
    tools carry a ``schedule_task`` branch on ``e2e_door_context`` and ``e2e_door_context_model_call``, the
    state tools one on ``state_merge`` and the projected ``notify_user`` one, so a schedule fires each; the
    conversations backend serves the channel and the API conversation doors. The fixture plugin's owned kinds
    ride along, so every owned kind a create reaches — the core's and a plugin's — is served."""
    probe_tools = _probe_tools_entry(with_backend_branches=True, with_schedule_branch=True)
    probe_tools["extensions"]["e2e_door_context"] = [["schedule_task"]]
    probe_tools["extensions"]["e2e_door_context_model_call"] = [["schedule_task"]]
    manifest = {
        "default_routers": "all",
        "channel_modules": [STUB_CHANNEL_MODULE],
        "extensions_modules": _EXTENSION_MODULES,
        "backend_module": variants.backend.module,
        "storage_module": variants.storage.module,
        "tools": [
            probe_tools,
            _INTERACTIONS_ENTRY,
            {**_STATES_TOOLS_ENTRY, "extensions": {"state_merge": [["schedule_task"]]}},
            _OWNED_KINDS_ENTRY,
        ],
        "api_tools": {**_PROJECTED_API_TOOLS, "extensions": {"notify_user": [["schedule_task"]]}},
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env.update(_memory_checkpoint_env())
    env["CONVERSATIONS_REDIS_URL"] = res.redis_url
    env["CONVERSATIONS_PREFIX"] = f"{res.bus_namespace}:conversations"
    env["E2E_FIXTURE_OWNED_KINDS_PATH"] = str(Path(res.storage_root).parent / "owned-kinds")
    # The stub channel refuses to start without the deployment's public address; the host is never dialled.
    env["TAI_PUBLIC_BASE_URL"] = PUBLIC_BASE_URL
    return StackConfig(
        name="doors",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=True,
        run_metrics=True,
        auth=False,
    )


def build_access_controlled_doors_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The doors stack with access control ON — the home of each door's acting principal under
    a key and of the ownership rule with a key acting.

    Same every-router, backend + scheduler wiring as ``build_doors_stack`` with the identity
    provider + Postgres policy store wired ON, so a key acts as its own principal on every door,
    and the accounts provider beside it, so a person signs in.
    Booted with ``seed_auth=True`` (the fixture passes it to ``boot_stack``) so the stack token is
    the seeded root key."""
    base = build_doors_stack(res, variants)
    manifest = {**base.manifest, "lifecycle_modules": [variants.identity.lifecycle_module]}
    env = {**base.env, "ACCESS_CONTROL_ENABLE": "true", **variants.identity.auth_provider_env()}
    return with_accounts_sign_in(replace(base, name="gated-doors", manifest=manifest, env=env, auth=True))


def build_plugin_doors_users_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The accounts profile mounting the accounts plugin's ``routes_users`` alone, plus the web channel.

    The accounts plugin's caller door has routes here and its public door none; the web channel
    plugin registers its caller door from both of its management route modules."""
    base = build_accounts_stack(res, variants)
    manifest = {
        **base.manifest,
        "routers_modules": [module for module in base.manifest["routers_modules"] if module != _ACCOUNTS_LOGIN_ROUTES],
        "channel_modules": [_WEB_CHANNEL_MODULE],
    }
    env = {**base.env, **_web_channel_env(res)}
    return replace(base, name="plugin-doors-users", manifest=manifest, env=env)
