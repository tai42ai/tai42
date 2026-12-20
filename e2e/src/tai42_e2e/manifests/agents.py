"""The agent stack profiles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_e2e.manifests.channels import _web_channel_env
from tai42_e2e.manifests.feature_env import _base_env, _memory_checkpoint_and_store_env, _redis_checkpoint_and_store_env
from tai42_e2e.manifests.tool_entries import (
    _CORE_ROUTERS,
    _EXTENSION_MODULES,
    _PROJECTED_API_TOOLS,
    _builtin_entries,
    _probe_tools_entry,
)
from tai42_e2e.topology import StackConfig, StackResources, Topology

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants


def build_agents_stack(res: StackResources, variants: Variants) -> StackConfig:
    """MULTIWORKER(1) + metrics + local stack resources with the in-process ``memory`` checkpoint/store
    provider."""
    manifest = {
        "default_routers": "none",
        "routers_modules": [*_CORE_ROUTERS, "tai42_skeleton.routers.agents"],
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env.update(_memory_checkpoint_and_store_env())
    return StackConfig(
        name="agents",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=True,
        auth=False,
    )


def build_agent_route_park_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile on a DURABLE agent state, its web route doors parking caller asks in-process.

    Its differences from ``build_bridge_stack``: the langgraph checkpoint and store on the production
    ``redis`` provider on the module-capable checkpoint Redis, and no model access (its doors bind tools).

    Only the ``web`` channel is carried: its public chat page + SSE stream ARE the medium a route's
    notice is read back on. Access control stays ON, as on the bridge profile, so the turn runs AS the
    route's runs_as key. The expiry reaper is pinned to 1s.

    NO backend worker and NO metrics process: the turn engine, the delivery machine and the expiry
    reaper are plain ``asyncio`` tasks and the probe tools are entered with no backend branches, so
    the module that drives it is ``backendless``."""
    if res.checkpoint_redis_url is None:
        raise RuntimeError(
            "build_agent_route_park_stack requires resources.checkpoint_redis_url; allocate_resources must run "
            "with allocate_checkpoint_db=True (and TAI_E2E_CHECKPOINT_REDIS_URL must be set)"
        )
    manifest = {
        "default_routers": "none",
        "lifecycle_modules": [variants.identity.lifecycle_module],
        "channel_modules": ["tai42_channel_web.register"],
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.conversations",
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.agents",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    env["CONVERSATIONS_REDIS_URL"] = res.redis_url
    env["CONVERSATIONS_PREFIX"] = f"{res.bus_namespace}:conversations"
    env.update(_redis_checkpoint_and_store_env(res))
    env.update(_web_channel_env(res))
    # Pin the expiry reaper cadence low so a park killed on expiry resolves in seconds rather than
    # on the 30s default; a live park with a far deadline is unaffected.
    env["INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS"] = "1"
    # Small delivery ceiling + backoff so an undeliverable answer reaches terminal fast.
    env["CONVERSATIONS_DELIVERY_MAX_ATTEMPTS"] = "2"
    env["CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS"] = "1"
    env["CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS"] = "1"
    return StackConfig(
        name="agent-route-park",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=False,
        run_metrics=False,
        auth=True,
        replica_b_origin_env_keys=["TAI_PUBLIC_BASE_URL"],
    )
