"""What the platform hands a kind at an ask's end, and what a kind answers from ``rewind`` and ``shutdown``."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.interactions.models.response import AskAnswer

#: Why a pending ask was withdrawn.
WithdrawCause = Literal[
    "stopped", "closed", "expired", "failed", "worker lost", "work ended", "cancelled", "engine gone"
]


class AskAnswered(BaseModel):
    """The ask was answered: the answer as a synchronous asker receives it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["answered"] = "answered"
    answer: AskAnswer


class AskExpired(BaseModel):
    """The ask reached its expiry unanswered."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["expired"] = "expired"


class AskWithdrawn(BaseModel):
    """The ask was withdrawn, and why."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Literal["withdrawn"] = "withdrawn"
    cause: WithdrawCause


#: An ask's end, a typed signal the kind reads by its ``outcome`` alone.
AskOutcome = Annotated[AskAnswered | AskExpired | AskWithdrawn, Field(discriminator="outcome")]


class RewindResult(BaseModel):
    """A rewind's result: whether the kind restored the workspace's files to the turn's start."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    files_restored: bool


class ShutdownResult(BaseModel):
    """A shutdown's result: the cause, one text a person reads, of what the kind owed and could not do; else ``None``.

    A failure stands until what was owed is done: every later call reports it again.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    failure: str | None = None


__all__ = ["AskAnswered", "AskExpired", "AskOutcome", "AskWithdrawn", "RewindResult", "ShutdownResult", "WithdrawCause"]
