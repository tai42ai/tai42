"""The scheduling stack profile."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.feature_env import _base_env, _memory_checkpoint_env
from tai42_e2e.manifests.tool_entries import (
    _CORE_ROUTERS,
    _EXTENSION_MODULES,
    _INTERACTIONS_ENTRY,
    _PROJECTED_API_TOOLS,
    _STATES_TOOLS_ENTRY,
    _probe_tools_entry,
)
from tai42_e2e.topology import StackConfig, StackResources, Topology

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants


def build_schedule_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS + backend + metrics carrying the ``schedule_task`` probe branch and
    the backend's scheduler process — the home of the scheduling spec.

    Held separate from the reload-heavy ``replicas`` profile because on celery a
    ``schedule_task`` tool riding preset reload churn can leave the prefork pool unable
    to dispatch. The split is not "scheduling never meets reload": the scheduling spec
    here drives a fleet reload while the schedule is live and asserts it survives, so the
    supported ``schedule_task`` + reload topology is covered on every backend leg. The
    boot engine spawns the scheduler process (``extra_backend_processes``) here."""
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": _EXTENSION_MODULES,
        "backend_module": variants.backend.module,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=True, with_schedule_branch=True),
            _INTERACTIONS_ENTRY,
            # The state tools carry a ``schedule_task`` branch here so a scheduled fire can
            # write a subject's record — the schedule door of the state store under test.
            {**_STATES_TOOLS_ENTRY, "extensions": {"state_merge": [["schedule_task"]]}},
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env.update(_memory_checkpoint_env())
    return StackConfig(
        name="schedule",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=True,
        run_metrics=True,
        auth=False,
    )


def build_schedule_recycle_stack(res: StackResources, variants: Variants, *, queue_name: str) -> StackConfig:
    """The schedule profile as one SUPERVISED serve worker, its queue name in the store.

    The deployment env does not set the backend's queue name, so the app may change it through its
    config doors; the change restarts every process that holds the old value, and the supervisor
    brings each back. The recycle step and the apply window are the recycle profile's."""
    base = build_schedule_stack(res, variants)
    key = variants.backend.queue_name_env
    return replace(
        base,
        name="schedule-recycle",
        topology=Topology.MULTIWORKER,
        workers=1,
        run_metrics=False,
        supervised=True,
        env={
            **{name: value for name, value in base.env.items() if name != key},
            "TAI_TOOL_RUNS_SHUTDOWN_DRAIN_SECONDS": "90",
            "TAI_BUS_APPLY_TIMEOUT": "330",
        },
        stored_env={**base.stored_env, key: queue_name},
    )
