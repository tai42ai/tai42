"""The build's sources read through the one check: the template as the session's identity, its files as its owner.

The session's identity is its ``key``, else its owner, bound as the engine door binds it. The holder reads the sources
before an open or a fork creates anything and again before every build, so a template disabled since the route's read
or no longer in the identity's reach, a pinned file disabled or no longer in the reach of the template's owner, or an
identity that cannot be bound refuses the build, ``build_refused`` with the check's or the bind's text. The build
itself runs under the same bind: ``kind.build`` reads each file the version pins as the template's owner, and whatever
else it reads as the session's identity.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.sessions import AgentTemplate
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.turn_binds import bound_session_identity
from tai42_skeleton.sessions.template_reach import BuildSources, reached_build_sources
from tai42_skeleton.template.stored_uses import held_by, sources_held


@asynccontextmanager
async def build_identity_scope(held: HeldSession) -> AsyncIterator[None]:
    """Bind the session's identity for the body; ``build_refused`` with the bind's text where it cannot be bound."""
    try:
        identity = await bound_session_identity(held.record)
    except IdentityBindError as unbound:
        raise StepFailedError("build_refused", error_text(unbound)) from unbound
    with execution_identity_scope(identity):
        yield


async def refuse_unreached_build_sources(template: AgentTemplate) -> BuildSources:
    """The build's sources of ``template``; ``build_refused`` where it or a file it pins is out of reach or disabled."""
    try:
        return await reached_build_sources(template)
    except (RecordDisabledError, RecordOutOfReachError) as exc:
        raise StepFailedError("build_refused", error_text(exc)) from exc


async def check_build_sources(held: HeldSession, template: AgentTemplate) -> None:
    """Refuse the build of ``template`` where the session's identity cannot be bound or a source is refused."""
    async with build_identity_scope(held):
        await refuse_unreached_build_sources(template)


@contextmanager
def pinned_files_scope(sources: BuildSources) -> Iterator[None]:
    """Read the pinned files of ``sources`` with their agent's owner's right in the body."""
    with sources_held(sources.files, held_by(sources.owner)):
        yield


__all__ = ["build_identity_scope", "check_build_sources", "pinned_files_scope", "refuse_unreached_build_sources"]
