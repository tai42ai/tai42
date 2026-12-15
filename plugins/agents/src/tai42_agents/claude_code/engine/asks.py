"""The questions the engine puts to the session's person, each from its ``ask`` frame to its end."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Final

from .delivery import Delivery
from .platform_waits import PlatformWaits
from .protocol import ABSENT, AnswerFrame, AskFrame, AskRaisedFrame

#: What an ask nobody answered before the platform's expiry ends with, whoever asked it.
QUESTION_EXPIRED: Final = "nobody answered before the question expired"


class Asks:
    """The asks of one engine life."""

    def __init__(self, *, delivery: Delivery, platform_waits: PlatformWaits) -> None:
        """Have asked nothing yet."""
        self._delivery = delivery
        self._platform_waits = platform_waits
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
        return await self._platform_waits.await_answer(end, wait=frame.seq, turn=frame.turn, work_id=frame.work_id)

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
