"""Response models for the sessions family."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel
from tai42_contract.sandbox import SandboxSleepCause
from tai42_contract.sessions import SessionRecord

#: What a session's compute is: its ledger row's ``state``, or ``none`` with no row.
SessionCompute = Literal["creating", "running", "asleep", "none"]


class SessionUsage(BaseModel):
    """A session's usage summed from its turn rows: the reader's own rows for a restricted key.

    Each figure is null where no turn row holds a value of it.
    """

    turns: int
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


class SessionView(SessionRecord):
    """One session as a reader receives it: the record, its state as read, and its compute."""

    compute: SessionCompute
    compute_cause: SandboxSleepCause | None = None
    compute_detail: str | None = None


class SessionDetail(SessionView):
    """One session's detail: the view and its usage."""

    usage: SessionUsage


class SessionListing(BaseModel):
    """The reader's sessions, newest first, and their ``total`` count."""

    items: list[SessionView]
    total: int


class InputAccepted(BaseModel):
    """An input written: its id, and the turn it started where the route's worker started it at once."""

    input_id: str
    turn: int | None


class StopAccepted(BaseModel):
    """A stop written: the turn running or waiting when it was, the one it can end."""

    turn: int


class FilePut(BaseModel):
    """A files put served: the workspace path it wrote and the bytes it carried."""

    path: str
    bytes: int


__all__ = [
    "FilePut",
    "InputAccepted",
    "SessionCompute",
    "SessionDetail",
    "SessionListing",
    "SessionUsage",
    "SessionView",
    "StopAccepted",
]
