"""The current asker: what a session hands its acts, deposited around them and read by whatever they call."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, NamedTuple, Protocol

from pydantic import BaseModel
from tai42_contract.conversations import ConversationRoute
from tai42_contract.interactions import AskAnswer

from tai42_skeleton.interactions.ask.shape import AskShape


class AnsweredConversation(NamedTuple):
    """The conversation a session's turn answers: the route it came through and the participant's address on it.

    A linked person's address is the one the turn's message came from; for a turn no message started, the one they
    last wrote from on the route.
    """

    route: ConversationRoute
    address: str


class SessionAsker(Protocol):
    """What a session hands its acts: its id, its owner, what its turn answers, and the raise of its asks."""

    @property
    def session_id(self) -> str:
        """The session the running act belongs to."""
        ...

    @property
    def owner(self) -> str:
        """The session owner's principal: every ask of the session is addressed to it."""
        ...

    async def answered_conversation(self) -> AnsweredConversation | None:
        """The conversation the running turn answers; ``None`` for a turn no route opened."""
        ...

    async def ask(
        self,
        shape: AskShape,
        *,
        answer_format: str,
        schema: type[BaseModel] | dict[str, Any] | None,
        verifier: Any,
        expiry_at: datetime | None,
    ) -> AskAnswer:
        """Raise the ask as the session's and return its answer once the session hands it."""
        ...


_SESSION_ASKER: ContextVar[SessionAsker | None] = ContextVar("tai42_session_asker", default=None)


@contextmanager
def session_asker(asker: SessionAsker) -> Iterator[None]:
    """Deposit ``asker`` for every ask raised inside the block."""
    token = _SESSION_ASKER.set(asker)
    try:
        yield
    finally:
        _SESSION_ASKER.reset(token)


def current_session_asker() -> SessionAsker | None:
    """The asker of the session the running act belongs to; ``None`` outside a session."""
    return _SESSION_ASKER.get()


__all__ = ["AnsweredConversation", "SessionAsker", "current_session_asker", "session_asker"]
