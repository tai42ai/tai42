"""The run of a call made after the reply: it may wait for an answer, but may not park on one, since nothing resumes it.

The run is known by its delivery identity, which its nested dispatches share and a stored run woken inside it does not.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, NamedTuple

from tai42_contract.interactions.caller_ask_landing import holder_caller_ask_landing
from tai42_contract.states.errors import DeferredCallRefusedError
from tai42_contract.tools import get_run_delivery_id

__all__ = ["deferred_run", "parked_call_refusal", "refuse_park_in_deferred_run"]


class _DeferredRun(NamedTuple):
    """The tool a deferred call runs and the delivery identity of its run."""

    tool: str
    run_delivery_id: str | None


_DEFERRED_RUN: ContextVar[_DeferredRun | None] = ContextVar("tai42_deferred_run", default=None)


@contextmanager
def deferred_run(tool: str) -> Iterator[None]:
    """Mark the run in force as that of the deferred call of ``tool``."""
    token = _DEFERRED_RUN.set(_DeferredRun(tool, get_run_delivery_id()))
    try:
        yield
    finally:
        _DEFERRED_RUN.reset(token)


def parked_call_refusal(tool: str) -> DeferredCallRefusedError:
    """The refusal of a deferred call of ``tool`` that parks."""
    return DeferredCallRefusedError(f"deferred call {tool!r} parked; a call after the reply cannot wait for an answer")


def refuse_park_in_deferred_run(to: Literal["user", "caller"]) -> None:
    """Refuse an ask addressed ``to`` that would park the run of a deferred call.

    A caller ask that a run holding the asking one takes parks nothing of the call.
    """
    run = _DEFERRED_RUN.get()
    if run is None or run.run_delivery_id != get_run_delivery_id():
        return
    holder = holder_caller_ask_landing()
    if to == "caller" and holder is not None and holder.can_land:
        return
    raise parked_call_refusal(run.tool)
