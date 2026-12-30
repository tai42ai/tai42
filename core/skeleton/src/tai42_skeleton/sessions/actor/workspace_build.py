"""The workspace's build: ``kind.build`` run while a build is due, each started build recorded before it writes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.sessions import AgentTemplate, SessionRecord
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.sessions.actor.build_sources import (
    build_identity_scope,
    pinned_files_scope,
    refuse_unreached_build_sources,
)
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.sessions.pinned_template import template_at

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


async def _documents_built(record: SessionRecord) -> list[AgentTemplate]:
    """The documents whose files may stand in the workspace ``record`` names: ``built_version``'s, then each started."""
    versions = [] if record.built_version is None else [record.built_version]
    return [await template_at(record.agent, version) for version in [*versions, *record.started_builds]]


async def build_workspace(holder: Holder, *, failure_code: str, built_from: SessionRecord) -> None:
    """Run ``kind.build`` while a build is due: the versions differ, or a build started and did not finish.

    ``built_from`` is the record whose ``built_version`` and ``started_builds`` name the workspace's files: the
    session's own, or a fork's source's; ``kind.build`` is handed their documents. The sources are read through the
    one check first, and the build's version is recorded as started before the build writes anything. The check and
    ``kind.build`` run under one bind of the session's identity, the files the version pins read as its agent's owner.
    """
    held = holder.held
    record = held.record
    if record.built_version == record.agent_version and not record.started_builds:
        return
    async with build_identity_scope(held):
        sources = await refuse_unreached_build_sources(held.template)
        previous = await _documents_built(built_from)
        async with held.fenced() as write:
            await write.set(held.session_id, started_builds=[*record.started_builds, record.agent_version])
        await held.reread()
        try:
            with pinned_files_scope(sources):
                await held.kind.build(holder.runtime, held.template, previous)
        except Exception as exc:
            raise StepFailedError(failure_code, error_text(exc)) from exc
    async with held.fenced() as write:
        await write.set(held.session_id, built_version=record.agent_version, started_builds=[])
    await held.reread()


__all__ = ["build_workspace"]
