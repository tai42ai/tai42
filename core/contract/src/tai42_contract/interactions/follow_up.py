"""The follow-up of a run: the tool to run once over the run's own successful end, however often the run paused.

Whoever starts a run with a follow-up declares it around the run. A question the run asks keeps it, and the work that
ends the run for good starts it; a run that ends in its own span is its starter's to follow up.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from pydantic import BaseModel, ConfigDict

__all__ = ["RunFollowUp", "current_follow_up", "follow_up_scope"]


class RunFollowUp(BaseModel):
    """The ``tool`` that follows a run up and the opaque JSON ``context`` it reads.

    ``run_delivery_id`` is the run it follows, ``None`` only as declared around a run whose id is not minted yet. The
    tool is run with the ``context``'s own keys, the run's ``result`` and the ``completion_id`` its end is delivered
    under, the same on every redelivery.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    context: dict[str, Any]
    run_delivery_id: str | None = None


_follow_up: ContextVar[RunFollowUp | None] = ContextVar("tai42_run_follow_up", default=None)


@contextmanager
def follow_up_scope(follow_up: RunFollowUp | None) -> Generator[None]:
    """Put ``follow_up`` in force for the span of its run; ``None`` withholds the one around a run that has none."""
    token = _follow_up.set(follow_up)
    try:
        yield
    finally:
        _follow_up.reset(token)


def current_follow_up() -> RunFollowUp | None:
    """The follow-up in force, naming its run: the one it was stored with, else the run in force."""
    # Function-local: the tools package imports this package.
    from tai42_contract.tools.call_frame import get_run_delivery_id

    follow_up = _follow_up.get()
    if follow_up is None or follow_up.run_delivery_id is not None:
        return follow_up
    return follow_up.model_copy(update={"run_delivery_id": get_run_delivery_id()})
