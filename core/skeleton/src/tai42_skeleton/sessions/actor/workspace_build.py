"""The workspace's build: ``kind.build`` run where the version the files were built from is not the session's."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.sessions.pinned_template import template_at

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


async def build_workspace(holder: Holder, *, failure_code: str, previous_version: int | None) -> None:
    """Run ``kind.build`` where ``built_version`` differs from ``agent_version`` and record the version it built.

    ``previous_version`` is the version the workspace's files were last built from: the record's
    ``built_version``, or a fork's source's. The sources are read through the one check first.
    """
    held = holder.held
    record = held.record
    if record.built_version == record.agent_version:
        return
    await check_build_sources(held, held.template)
    previous = None if previous_version is None else await template_at(record.agent, previous_version)
    try:
        await held.kind.build(holder.runtime, held.template, previous)
    except Exception as exc:
        raise StepFailedError(failure_code, str(exc) or type(exc).__name__) from exc
    async with held.fenced() as write:
        await write.set(held.session_id, built_version=record.agent_version)
    await held.reread()


__all__ = ["build_workspace"]
