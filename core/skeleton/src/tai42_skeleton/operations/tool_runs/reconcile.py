"""The create of a tool-run record, and its ``lost`` reconciliation.

``lost`` is computed-and-persisted one way: the FIRST read of a record still
``running`` whose liveness key has expired writes ``status: lost``. Its tool is not run again.
"""

from __future__ import annotations

import secrets
from typing import Any

import tai42_skeleton.operations.tool_runs as _pkg

from .models import _LOST, _RUNNING
from .store import ToolRunStore

# The package this submodule belongs to; ``_now`` and ``tool_runs_settings`` are read
# THROUGH it at call time so a package-alias ``setattr`` on this generation takes effect.


async def _reconcile_lost_with_liveness(
    r: Any, store: ToolRunStore, run_id: str, record: dict[str, str], liveness_present: bool, ttl: int
) -> dict[str, str]:
    """Persist ``lost`` one way when a still-``running`` record has lost its liveness key.

    ``liveness_present`` is ``False`` when a dead supervisor's ``finally`` never
    wrote a terminal record. The write is a compare-and-set gated on ``running``
    (``mark_terminal_if_running``): should the supervisor's
    own terminal write land between this reader's GET and the CAS, the CAS is
    rejected and the real terminal record is re-read rather than reporting a stale
    ``lost``. A live run keeps its liveness key, so it is never reconciled.
    """
    if record.get("status") != _RUNNING or liveness_present:
        return record
    finished_at = _pkg._now().isoformat()
    if not await store.mark_terminal_if_running(r, run_id, {"status": _LOST, "finished_at": finished_at}, ttl):
        # The supervisor reached a terminal state first — reflect the real record.
        return await store.get_run(r, run_id) or record
    return {**record, "status": _LOST, "finished_at": finished_at}


async def create_recorded_run(
    r: Any, store: ToolRunStore, tool_name: str, *, principal: str | None, key: str | None
) -> str:
    """Persist a new ``running`` record, the one create both detached-record doors share; returns its ``run_id``.

    The doors are the background submit and the inline ``run_recorded`` of a hook or trigger fire. The
    record's TTLs and index bound are read from the tool-runs settings at the write.
    """
    run_id = secrets.token_urlsafe(16)
    started = _pkg._now()
    await store.create_run(
        r,
        run_id,
        tool_name,
        started.isoformat(),
        started.timestamp(),
        result_ttl_seconds=_pkg.tool_runs_settings().result_ttl_seconds,
        liveness_ttl_seconds=_pkg.tool_runs_settings().liveness_ttl_seconds,
        recent_runs_limit=_pkg.tool_runs_settings().recent_runs_limit,
        principal=principal,
        key=key,
    )
    return run_id


async def _reconcile_lost(r: Any, store: ToolRunStore, run_id: str, record: dict[str, str], ttl: int) -> dict[str, str]:
    """Single-record ``lost`` reconciliation for the GET-by-id door.

    Reads the run's liveness only while it is still ``running`` (a terminal record
    is never reconciled), then applies ``_reconcile_lost_with_liveness``.
    """
    liveness_present = record.get("status") == _RUNNING and await store.liveness_present(r, run_id)
    return await _reconcile_lost_with_liveness(r, store, run_id, record, liveness_present, ttl)
