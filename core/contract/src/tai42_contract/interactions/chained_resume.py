"""Binding the chain routing around a nested dispatch, with the door and the holder's declaration of its dispatcher."""

from __future__ import annotations

from contextvars import Token

from tai42_contract.interactions.caller_ask_landing import holder_caller_ask_landing
from tai42_contract.interactions.continuation import ChainedResume, Dispatcher, ResumeFrame, resume_frame
from tai42_contract.interactions.run_door_view import see_run_door

__all__ = ["reset_chained_resume", "set_chained_resume"]


def set_chained_resume(routing: ChainedResume | None) -> Token[ResumeFrame]:
    """Bind ``routing`` as the current nested dispatch's chain routing and return the reset token.

    The lineage is not extended here: the routing's key joins it only when a nested run binds its
    continuation under it (:func:`~tai42_contract.interactions.set_resume_continuation_tool`). A
    ``None`` routing starts a new, empty lineage: a dispatch nothing can wait on keeps no chain of
    an outer dispatch.

    The dispatching run's door and its holder's caller-ask declaration are read here, in its own
    frame (:func:`~tai42_contract.interactions.chained_door`,
    :func:`~tai42_contract.interactions.chained_holder_landing`): what the dispatch reaches may run in
    another run's.
    """
    frame = resume_frame.get()
    if routing is None:
        return resume_frame.set(frame._replace(routing=None, lineage=(), dispatcher=None))
    dispatcher = Dispatcher(see_run_door(), holder_caller_ask_landing())
    return resume_frame.set(frame._replace(routing=routing, dispatcher=dispatcher))


def reset_chained_resume(token: Token[ResumeFrame]) -> None:
    """Restore the chain routing and its lineage to the values captured in ``token``."""
    resume_frame.reset(token)
