"""The build's sources read through the one check as the session's identity: the template and each file it pins.

The session's identity is its ``key``, else its owner, bound as the engine door binds it. The holder reads the sources
before an open or a fork creates anything and again before every build, so a template or a pinned file disabled since
the route's read — or no longer the identity's — or an identity that cannot be bound refuses the build,
``build_refused`` with the check's or the bind's text. The build itself runs under the same bind, so ``kind.build``
reads each source it pins through the one check as that identity.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.sessions import AgentTemplate

from tai42_skeleton.authz.execution import IdentityBindError, execution_identity_scope
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.turn_binds import bound_session_identity
from tai42_skeleton.sessions.template_reach import reached_build_sources


@asynccontextmanager
async def build_identity_scope(held: HeldSession) -> AsyncIterator[None]:
    """Bind the session's identity for the body; ``build_refused`` with the bind's text where it cannot be bound."""
    try:
        identity = await bound_session_identity(held.record)
    except IdentityBindError as unbound:
        raise StepFailedError("build_refused", error_text(unbound)) from unbound
    with execution_identity_scope(identity):
        yield


async def refuse_unreached_build_sources(template: AgentTemplate) -> None:
    """Refuse the build of ``template`` where the bound identity is refused a source it pins: ``build_refused``."""
    try:
        await reached_build_sources(template)
    except (RecordDisabledError, RecordOutOfReachError) as exc:
        raise StepFailedError("build_refused", error_text(exc)) from exc


async def check_build_sources(held: HeldSession, template: AgentTemplate) -> None:
    """Refuse the build of ``template`` where the session's identity is not bound or is refused a source it pins."""
    async with build_identity_scope(held):
        await refuse_unreached_build_sources(template)


__all__ = ["build_identity_scope", "check_build_sources", "refuse_unreached_build_sources"]
