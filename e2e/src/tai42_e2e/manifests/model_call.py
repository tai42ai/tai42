"""The model call's stack profiles."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from tai42_e2e.manifests.feature_env import _llm_env, _memory_checkpoint_env, _redis_checkpoint_env
from tai42_e2e.manifests.ownership import build_ownership_stack
from tai42_e2e.topology import StackConfig, StackResources

if TYPE_CHECKING:
    from tai42_e2e.tcprelay import TcpRelay
    from tai42_e2e.variants import Variants

#: The redelivery horizon of the bounds stack: how long a resume, a give-up, a kill and a call's wait on a paused
#: thread are each tried for.
MODEL_CALL_HORIZON_SECONDS = 12

#: The model that writes the summary on the summary stack.
MODEL_CALL_SUMMARY_MODEL = "e2e-summary"

#: The model call's own route, the door table that lists its door, and the checkpoint sweep a paused call outlives.
_MODEL_CALL_ROUTERS = [
    "tai42_skeleton.routers.model_call",
    "tai42_skeleton.routers.doors",
    "tai42_skeleton.routers.checkpoints",
]

#: The tools entry of the hundred-tool reach and the tool named ``tool_search``.
_REACH_TOOLS_ENTRY = {"title": "e2e-reach", "module": "tai42_e2e_fixtures.reach_tools"}


def build_model_call_memory_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The ownership stack with the routes of the model call, the door table and the checkpoint sweep mounted, its
    model the scripted stub and its threads on the in-process ``memory`` checkpoint store, which survives no restart,
    so an async ask inside a model call is refused.

    Two replicas, access control on (a thread and a pending media are their principal's), the conversation routes
    and the recording channels; the projected ``model_call`` carries a ``schedule_task`` branch beside
    ``session_input``'s, so a schedule fires a model call; the pause index on the stack's Redis; the expiry reaper
    passes every second; the hundred-tool reach of ``tai42_e2e_fixtures.reach_tools`` is loaded."""
    base = build_ownership_stack(res, variants)
    api_tools = base.manifest["api_tools"]
    manifest = {
        **base.manifest,
        "routers_modules": [*base.manifest["routers_modules"], *_MODEL_CALL_ROUTERS],
        "tools": [*base.manifest["tools"], _REACH_TOOLS_ENTRY],
        "api_tools": {
            **api_tools,
            "extensions": {**api_tools.get("extensions", {}), "model_call": [["schedule_task"]]},
        },
    }
    env = {
        **base.env,
        **_llm_env(res),
        **_memory_checkpoint_env(),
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
    return replace(base, name="model-call", env={**base.env, **_redis_checkpoint_env(res)})


def build_model_call_summary_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The model-call stack whose context overflow summarizes: a conversation past a hundred tokens has all but its
    last two messages replaced by a summary, which ``MODEL_CALL_SUMMARY_MODEL`` writes."""
    base = build_model_call_stack(res, variants)
    env = {
        **base.env,
        "CONTEXT_OVERFLOW_METHODS": '["summarization"]',
        "SUMMARIZATION_MIDDLEWARE_TRIGGER_TOKENS": "100",
        "SUMMARIZATION_MIDDLEWARE_KEEP_MESSAGES": "2",
        "SUMMARIZATION_MIDDLEWARE_MODEL": MODEL_CALL_SUMMARY_MODEL,
    }
    return replace(base, name="model-call-summary", env=env)


def build_model_call_bounds_stack(res: StackResources, variants: Variants, relay: TcpRelay) -> StackConfig:
    """The model-call stack whose platform tries an owed resume or kill again within a second and gives it up after
    ``MODEL_CALL_HORIZON_SECONDS``, its pause index reached through ``relay`` on the stack's own Redis DB."""
    base = build_model_call_stack(res, variants)
    url = urlunsplit(urlsplit(res.redis_url)._replace(netloc=f"{relay.listen_host}:{relay.port}"))
    env = {
        **base.env,
        "TAI_MODEL_CALL_REDIS_URL": url,
        "INTERACTIONS_IDLE_TTL_SECONDS": str(MODEL_CALL_HORIZON_SECONDS),
        "INTERACTIONS_REDELIVERY_DELAY_SECONDS": "1",
    }
    return replace(base, name="model-call-bounds", env=env)


__all__ = [
    "MODEL_CALL_HORIZON_SECONDS",
    "MODEL_CALL_SUMMARY_MODEL",
    "build_model_call_bounds_stack",
    "build_model_call_memory_stack",
    "build_model_call_stack",
    "build_model_call_summary_stack",
]
