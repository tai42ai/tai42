"""The registry of the running tool-run supervisors, each tagged with the epoch that admitted its run."""

from __future__ import annotations

import asyncio
import weakref
from contextvars import ContextVar
from typing import Any

# The spawned supervisor tasks are held here so the event loop keeps a strong
# reference (``asyncio`` only holds a weak one) — a dropped task would be
# garbage-collected mid-run. Each task removes itself on completion. Every task is
# tagged with the serving epoch that ADMITTED its run, so an epoch retire drains only
# that generation's in-flight runs and never a run admitted on the fresh epoch.
_SUPERVISORS: set[asyncio.Task[None]] = set()
_SUPERVISOR_EPOCH: dict[asyncio.Task[None], int] = {}

# The enrolled supervisor whose run the current code belongs to. Set in the supervisor
# task's own context at enrollment, so every task the run spawns (an agent's tool node
# runs each tool call in a child task) carries it too. Held weakly: every snapshot of such a
# context keeps what the variable holds.
_running_supervisor: ContextVar[weakref.ref[asyncio.Task[None]] | None] = ContextVar("running_supervisor", default=None)


def _enroll_supervisor(task: asyncio.Task[None], epoch: int | None) -> None:
    """Register ``task`` in the drain registry and tag it with ``epoch``, the number of the one that ADMITTED its run.

    A whole-server drain cancels-and-awaits it and an epoch retire drains
    exactly this generation's runs — sequencing its terminal write ahead of the pooled
    clients' close. A ``None`` epoch (a loop-less unit context) tags nothing. ``task`` is
    enrolled before its first step, so its context is not yet entered and the run's own
    supervisor is set in it.
    """
    context = task.get_context()
    context.run(_running_supervisor.set, weakref.ref(task))
    _SUPERVISORS.add(task)
    if epoch is not None:
        _SUPERVISOR_EPOCH[task] = epoch


def running_supervisor() -> tuple[asyncio.Task[Any], int] | None:
    """The enrolled supervisor whose run this code belongs to and the epoch number that admitted the run.

    Found in the supervisor's task and in every task its run spawned. ``None`` outside a
    run, once the run has finished (a task that outlived it acts for no run), or for a run
    no epoch tagged. The reload gate reads it to record a supervised run that drives a
    reload, so that generation's retire leaves it running.
    """
    ref = _running_supervisor.get()
    task = None if ref is None else ref()
    if task is None or task.done() or task not in _SUPERVISORS:
        return None
    epoch = _SUPERVISOR_EPOCH.get(task)
    return None if epoch is None else (task, epoch)


def _discard_supervisor(task: asyncio.Task[None]) -> None:
    """Drop the registry's strong reference and epoch tag for a finished supervisor.

    Releases no concurrency slot — the run that reserved one releases it in its own done-callback.
    """
    _SUPERVISORS.discard(task)
    _SUPERVISOR_EPOCH.pop(task, None)
