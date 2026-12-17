"""The agent stack profiles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_e2e.manifests.channels import _web_channel_env
from tai42_e2e.manifests.feature_env import _base_env, _llm_env, _memory_agent_state_env, _redis_agent_state_env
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
    """MULTIWORKER(1) + metrics over the scripted LLM/embedding stub + local stack resources with the
    in-process ``memory`` checkpoint/store provider."""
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
    env.update(_memory_agent_state_env())
    env.update(_llm_env(res))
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


# The shared-value threshold of the agents-redis stack, in bytes.
AGENTS_REDIS_SHARED_VALUE_BYTES = 1024


def build_agents_redis_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS + metrics — the production-default langgraph ``redis``
    checkpoint/store provider on the module-capable checkpoint Redis.

    Two ``--workers 1`` masters on two ports give deterministic A-then-B
    addressing (MULTIWORKER load-balances one port and cannot target a specific
    worker), so the cross-worker resume test can checkpoint a thread via replica A
    and resume it via replica B. ``tools_agent`` exercises the checkpoint resume
    seam (it wires a checkpointer, no store); ``retrieval_tools_agent`` exercises
    the redis STORE round-trip (it embeds into and searches the langgraph store).
    The whole-package coverage lives on the memory-provider ``build_agents_stack``."""
    manifest = {
        "default_routers": "none",
        "routers_modules": [*_CORE_ROUTERS, "tai42_skeleton.routers.agents"],
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            *_builtin_entries(),
        ],
        "agents": [
            {"title": "tai-agents-tools", "module": "tai42_agents.tools_agent", "include": ["tools_agent"]},
            {
                "title": "tai-agents-retrieval",
                "module": "tai42_agents.retrieval_tools_agent",
                "include": ["retrieval_tools_agent"],
            },
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env.update(_redis_agent_state_env(res))
    env.update(_llm_env(res))
    # A checkpoint sub-value above 1 KiB is stored once per thread and referenced, so a
    # conversation turn carrying a large message crosses replicas through a shared value.
    env["LLM_PROVIDER_CHECKPOINT_SHARED_VALUE_BYTES"] = str(AGENTS_REDIS_SHARED_VALUE_BYTES)
    return StackConfig(
        name="agents-redis",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=False,
        run_metrics=True,
        auth=False,
    )


def build_agent_route_park_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The bridge profile on a DURABLE agent state, its web route doors parking caller asks in-process.

    The one difference from ``build_bridge_stack`` the stack carries: the langgraph checkpoint and store
    on the production ``redis`` provider on the module-capable checkpoint Redis, with the agents
    plugin's durable park index (``TAI_AGENTS_REDIS_URL``).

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
        "agents": [
            {"title": "tai-agents-tools", "module": "tai42_agents.tools_agent", "include": ["tools_agent"]},
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    env["CONVERSATIONS_REDIS_URL"] = res.redis_url
    env["CONVERSATIONS_PREFIX"] = f"{res.bus_namespace}:conversations"
    env.update(_redis_agent_state_env(res))
    env.update(_llm_env(res))
    env.update(_web_channel_env(res))
    # The agents plugin's durable park index (reverses a parked interaction id to its parked
    # run) rides the plain feature Redis; the async ask refuses loudly without it.
    env["TAI_AGENTS_REDIS_URL"] = res.redis_url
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


def build_agent_async_park_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS + redis checkpoint, no backend — the AGENT async ``ask`` park lifecycle.

    The agents-plugin counterpart to ``build_async_park_stack``: a real ``tools_agent`` run
    parks on an async ``ask`` (raised by the ``e2e_agent_async_ask`` probe tool the model
    calls) and is resumed on the OTHER replica — by an answer through B's ``/answer`` door or by
    the 1s expiry reaper — through the agents plugin's own durable park index. The langgraph
    checkpoint is the production-default ``redis`` provider on the module-capable checkpoint
    Redis, so the paused graph crosses the worker boundary; the park index rides the plain
    feature Redis (``TAI_AGENTS_REDIS_URL``). Loading ``tools_agent`` alone registers the hidden
    ``agent_resume`` continuation the park fires (any park-capable agent module does through the
    shared park machinery), and its simpler loop drives the run. Auth off, so the probe tool
    binds the synthetic identity ``ask`` needs. The ``chain`` branch of the undeclared parking
    probe (``e2e_undeclared_park_chain``) lets a spec drive the undeclared-park refusal from a
    branch the model calls, beside the run-tool door and the MCP edge."""
    if res.checkpoint_redis_url is None:
        raise RuntimeError(
            "build_agent_async_park_stack requires resources.checkpoint_redis_url; allocate_resources must run "
            "with allocate_checkpoint_db=True (and TAI_E2E_CHECKPOINT_REDIS_URL must be set)"
        )
    manifest = {
        "default_routers": "none",
        "routers_modules": [*_CORE_ROUTERS, "tai42_skeleton.routers.agents"],
        "extensions_modules": [
            "tai42_toolbox.extensions.prometheus",
            "tai42_toolbox.extensions.proxy",
            "tai42_toolbox.extensions.chain",
        ],
        "tools": [
            _probe_tools_entry(with_backend_branches=False, with_undeclared_park_chain=True),
            *_builtin_entries(),
        ],
        "agents": [
            {"title": "tai-agents-tools", "module": "tai42_agents.tools_agent", "include": ["tools_agent"]},
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env.update(_redis_agent_state_env(res))
    env.update(_llm_env(res))
    # The agents plugin's own durable park index (reverses a parked interaction id to its
    # parked run) rides the plain feature Redis; the async ask refuses loudly without it.
    env["TAI_AGENTS_REDIS_URL"] = res.redis_url
    # An async ask park has no blocking waiter, so the expiry leg only resumes when the
    # reaper trips; pin its cadence low so it resumes in seconds rather than on the 30s default.
    env["INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS"] = "1"
    return StackConfig(
        name="agent-async-park",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=False,
        run_metrics=True,
        auth=False,
    )
