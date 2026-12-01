"""The build's sources read through the one check as the session's owner: the template and each skill's stored file.

The holder reads them before an open or a fork creates anything and again before every build, so a
template or a skill source disabled since the route's read — or no longer the owner's — refuses the
build, ``build_refused`` with the check's text.
"""

from __future__ import annotations

from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.sessions import AgentTemplate

from tai42_skeleton.authz.execution import execution_identity_scope, rebuild_execution_identity
from tai42_skeleton.operations.sessions.template_ownership import reached_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.sessions.actor.held import HeldSession


async def check_build_sources(held: HeldSession, template: AgentTemplate) -> None:
    """Refuse the build of ``template`` where the one check refuses its owner the template or a skill source."""
    owner = held.record.owner
    identity = await rebuild_execution_identity(owner)
    if identity is None:
        raise StepFailedError("build_refused", f"the owner {owner} of session {held.session_id} cannot be bound")
    with execution_identity_scope(identity):
        try:
            await reached_build_sources(template)
        except (RecordDisabledError, RecordOutOfReachError) as exc:
            raise StepFailedError("build_refused", str(exc)) from exc


__all__ = ["check_build_sources"]
