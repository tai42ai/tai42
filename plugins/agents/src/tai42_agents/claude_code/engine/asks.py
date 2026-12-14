"""The questions the engine puts to the session's person, each from its ``ask`` frame to its end."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
from typing import Protocol

from .delivery import Delivery
from .protocol import ABSENT, AnswerFrame, AskFrame, AskRaisedFrame


class WaitOnPlatform(Protocol):
    """Stops the clock of a turn while ``wait`` goes on."""

    def __call__(self, wait: Hashable, *, turn: int) -> None:
        """Count nothing of ``turn``'s time until the platform answered ``wait``."""
        ...


class Asks:
    """The asks of one engine life."""

    def __init__(
        self,
        *,
        delivery: Delivery,
        wait_on_platform: WaitOnPlatform,
        platform_answered: Callable[[Hashable], None],
    ) -> None:
        """Have asked nothing yet."""
        self._delivery = delivery
        self._wait_on_platform = wait_on_platform
        self._platform_answered = platform_answered
        # Each ask's end, by the ``seq`` of its frame until the platform raised it.
        self._unraised: dict[int, asyncio.Future[AskRaisedFrame | AnswerFrame]] = {}
        # Then by the platform's id, for the engine's life: an answer may be handed again after its ask's end.
        self._raised: dict[str, asyncio.Future[AskRaisedFrame | AnswerFrame]] = {}

    async def ask(self, build: Callable[[int], AskFrame]) -> AskRaisedFrame | AnswerFrame:
        """Send the ask ``build`` makes of its ``seq``, and wait for its end: its refusal, or its answer.

        The clock of its turn stands meanwhile; background work's ask stops none.
        """
        frame = self._delivery.send(build)
        end = self._unraised[frame.seq] = asyncio.get_running_loop().create_future()
        if frame.work_id is ABSENT:
            self._wait_on_platform(frame.seq, turn=frame.turn)
        try:
            return await end
        finally:
            self._platform_answered(frame.seq)

    def take_raised(self, frame: AskRaisedFrame) -> None:
        """Take the platform's id of an ask, or its refusal, which ends it."""
        end = self._unraised.pop(frame.seq)
        if frame.ask_id is ABSENT:
            _end(end, frame)
        else:
            self._raised[frame.ask_id] = end

    def take_answer(self, frame: AnswerFrame) -> bool:
        """Hand an ask its answer; ``False`` where no ask of this life has the id.

        One that has ended already, or whose asker is gone, is left as it is.
        """
        end = self._raised.get(frame.ask_id)
        if end is None:
            return False
        _end(end, frame)
        return True


def _end(end: asyncio.Future[AskRaisedFrame | AnswerFrame], frame: AskRaisedFrame | AnswerFrame) -> None:
    if not end.done():
        end.set_result(frame)
