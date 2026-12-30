"""How many attempts a hook run gets."""

from __future__ import annotations

from . import runtime
from .models import HookRun


async def max_attempts(job: HookRun) -> int:
    """The attempts in all ``job`` gets: its hook's own where the hook sets them, else the installation's.

    The hook is read as it stands now, so an edit reaches a run already waiting; a hook that is gone
    leaves the installation's.
    """
    manager = runtime.manager()
    hook = (await manager.list_hooks_by_topic(job.topic)).get(job.hook)
    if hook is None or hook.run_max_attempts is None:
        return manager.settings.run_max_attempts
    return hook.run_max_attempts
