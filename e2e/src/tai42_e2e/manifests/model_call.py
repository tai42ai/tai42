"""The model call's stack profiles."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.feature_env import _llm_env, _memory_agent_state_env, _redis_agent_state_env
from tai42_e2e.manifests.ownership import build_ownership_stack
from tai42_e2e.topology import StackConfig, StackResources

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

_MODEL_CALL_ROUTER = "tai42_skeleton.routers.model_call"


def build_model_call_memory_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The ownership stack with the model call's route mounted, its model the scripted stub and its threads on the
    in-process ``memory`` checkpoint store, which survives no restart, so an async ask inside a model call is refused.

    Two replicas, access control on (a thread and a pending media are their principal's), the conversation routes
    and the recording channels; the projected ``model_call`` carries a ``schedule_task`` branch beside
    ``session_input``'s, so a schedule fires a model call; the pause index on the stack's Redis; the expiry reaper
    passes every second."""
    base = build_ownership_stack(res, variants)
    api_tools = base.manifest["api_tools"]
    manifest = {
        **base.manifest,
        "routers_modules": [*base.manifest["routers_modules"], _MODEL_CALL_ROUTER],
        "api_tools": {
            **api_tools,
            "extensions": {**api_tools.get("extensions", {}), "model_call": [["schedule_task"]]},
        },
    }
    env = {
        **base.env,
        **_llm_env(res),
        **_memory_agent_state_env(),
        "TAI_MODEL_CALL_REDIS_URL": res.redis_url,
        "INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS": "1",
    }
    return replace(base, name="model-call-memory", manifest=manifest, env=env)


def build_model_call_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The model-call stack with its threads on the production ``redis`` checkpoint store, on the module-capable
    checkpoint Redis: a thread written on one replica is read on the other, and a paused call resumes there."""
    if res.checkpoint_redis_url is None:
        raise RuntimeError(
            "build_model_call_stack requires resources.checkpoint_redis_url; allocate_resources must run "
            "with allocate_checkpoint_db=True (and TAI_E2E_CHECKPOINT_REDIS_URL must be set)"
        )
    base = build_model_call_memory_stack(res, variants)
    return replace(base, name="model-call", env={**base.env, **_redis_agent_state_env(res)})


__all__ = ["build_model_call_memory_stack", "build_model_call_stack"]
