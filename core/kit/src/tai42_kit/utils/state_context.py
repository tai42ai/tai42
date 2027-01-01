"""The ambient state context as the kit and the execution backends below the skeleton see it.

The carrier lives in the contract (:mod:`tai42_contract.states.context`), so a run's door can be read there; a backend
worker firing a scheduled job wraps the tool run in :func:`state_context` here, and the skeleton's write chokepoint
reads it back through :func:`current_state_context`.
"""

from __future__ import annotations

from tai42_contract.states import StateSubject, SubjectCandidates
from tai42_contract.states.context import current_state_context, state_context


def subject_candidates(subject: StateSubject | None) -> SubjectCandidates | None:
    """The candidates a door that resolved ``subject`` alone deposits; ``None`` where it resolved none."""
    if subject is None:
        return None
    return SubjectCandidates(
        target_kind=subject.target_kind, target_name=subject.target_name, by_kind={subject.kind: subject.key}
    )


__all__ = ["current_state_context", "state_context", "subject_candidates"]
