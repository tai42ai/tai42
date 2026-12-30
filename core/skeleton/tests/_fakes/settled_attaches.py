"""A state binding as a run settled it, for the tests that hand a run's end its updates."""

from __future__ import annotations

from tai42_contract.states import SettledAttach, SettledUpdate, StateBinding, StateSubject

THREAD_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")


def settled(
    binding: StateBinding, subject: StateSubject = THREAD_SUBJECT, *, owner: str = "alice"
) -> list[SettledAttach]:
    """Every attach of ``binding`` engaged, each settled on ``subject``, of a door ``owner`` holds."""
    return [
        SettledAttach(
            state=attach.state,
            subject=subject,
            updates=[SettledUpdate(update=update, owner=owner) for update in attach.updates],
        )
        for attach in binding.states
    ]
