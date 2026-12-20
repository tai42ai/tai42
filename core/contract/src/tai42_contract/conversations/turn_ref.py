"""The ambient in-process conversation-turn seam.

For the duration of a conversation turn the platform deposits WHICH turn is in flight here;
in-process code reads it to learn the turn it serves without the reference being threaded
through every call. Outside any turn the reader returns ``None``.

The channel lives in the CONTRACT (not the skeleton) on purpose: a reader (a tool body, a
plugin) and the turn engine that arms it can sit in different packages that share only
:mod:`tai42_contract`, so the ambient channel must live in the layer both may import. The
contract interprets NOTHING about the deposited reference — a logic-free channel, mirroring
the tool-invocation ContextVar discipline.

A task created inside a deposited block runs on a COPY and keeps the deposit for its lifetime,
so a run's fan-out and a detached continuation stay attributed to the turn.

Beside the reference the turn deposits its :class:`HandOverReceipt`: the call that writes the
turn's handed lines and message into its own thread marks it as that write lands, and the turn
reads it when its dispatch ends. A copied context shares the one receipt object, so a mark made
in a task the dispatch started reaches the turn.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

from pydantic import BaseModel, ConfigDict


class ConversationTurnRef(BaseModel):
    """The conversation turn currently in flight.

    ``message_id`` is the lead message the turn runs on, ``route_name`` the route it runs under;
    the turn's thread is its lead message's. The door context's thread
    (:attr:`~tai42_contract.states.StateContext.thread`) is the run's, which in a resumed run is the
    parked run's.
    Frozen — a deposited reference is a fact of the active turn, never mutated in place.
    """

    model_config = ConfigDict(frozen=True)

    message_id: str
    route_name: str


class HandOverReceipt:
    """Whether the turn's handed lines and message were written where the dispatch keeps them.

    Starts unmarked; :meth:`mark` records the write, once and for good.
    """

    __slots__ = ("_marked",)

    def __init__(self) -> None:
        """An unmarked receipt."""
        self._marked = False

    @property
    def marked(self) -> bool:
        """Whether the hand-over's write landed."""
        return self._marked

    def mark(self) -> None:
        """Record that the hand-over's write landed."""
        self._marked = True


_current_conversation_turn: ContextVar[ConversationTurnRef | None] = ContextVar(
    "tai42_current_conversation_turn", default=None
)


_current_hand_over_receipt: ContextVar[HandOverReceipt | None] = ContextVar(
    "tai42_current_hand_over_receipt", default=None
)


def current_conversation_turn() -> ConversationTurnRef | None:
    """The conversation turn in flight for the current context, or ``None`` outside any turn."""
    return _current_conversation_turn.get()


def set_conversation_turn(turn: ConversationTurnRef) -> Token[ConversationTurnRef | None]:
    """Deposit ``turn`` as the in-flight conversation turn for the current context.

    Pass the returned token to :func:`reset_conversation_turn` to restore the previous value.
    Nested deposits re-set for the inner turn and restore the outer value on reset — ContextVar
    token discipline.
    """
    return _current_conversation_turn.set(turn)


def reset_conversation_turn(token: Token[ConversationTurnRef | None]) -> None:
    """Restore the in-flight conversation turn to the value captured in ``token``.

    ``token`` is the return value of the matching :func:`set_conversation_turn` call.
    """
    _current_conversation_turn.reset(token)


def current_hand_over_receipt() -> HandOverReceipt | None:
    """The in-flight turn's hand-over receipt for the current context, or ``None`` where none is deposited."""
    return _current_hand_over_receipt.get()


def set_hand_over_receipt(receipt: HandOverReceipt | None) -> Token[HandOverReceipt | None]:
    """Deposit ``receipt`` as the in-flight turn's hand-over receipt for the current context; ``None`` deposits none.

    Pass the returned token to :func:`reset_hand_over_receipt` to restore the previous value.
    """
    return _current_hand_over_receipt.set(receipt)


def reset_hand_over_receipt(token: Token[HandOverReceipt | None]) -> None:
    """Restore the in-flight turn's hand-over receipt to the value captured in ``token``."""
    _current_hand_over_receipt.reset(token)


__all__ = [
    "ConversationTurnRef",
    "HandOverReceipt",
    "current_conversation_turn",
    "current_hand_over_receipt",
    "reset_conversation_turn",
    "reset_hand_over_receipt",
    "set_conversation_turn",
    "set_hand_over_receipt",
]
