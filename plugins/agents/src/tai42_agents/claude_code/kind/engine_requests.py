"""The engine's requests to the platform: a call of a tool, a tool's definition, a question to the session's person.

Each is acted on as whoever made it, beside the reading of the next frames, and ends in one answer to its frame: what
the platform gave, or the text of what it refused or failed on.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Final

from tai42_contract.agent_kinds import SessionRuntime, TurnRuntime, WorkRuntime
from tai42_contract.interactions.models.formats import AnswerFormat

from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    AskFrame,
    AskRaisedFrame,
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
)
from tai42_agents.claude_code.kind.delivery import Delivery, UnsendableFrameError

logger = logging.getLogger(__name__)

RequestFrame = CallFrame | DescribeFrame | AskFrame
RequestAnswer = CallResultFrame | DescribeResultFrame | AskRaisedFrame

#: The runtime a turn's own acts go through: the session's for an input's turn, the bound one for the engine's own.
RuntimeOfTurn = Callable[[SessionRuntime, int], SessionRuntime | TurnRuntime]
#: The runtime bound to an open work.
RuntimeOfWork = Callable[[SessionRuntime, str], WorkRuntime]

_NO_CAUSE: Final = "the platform gave no cause"


class EngineRequests:
    """The requests of one hold's engine that are being acted on.

    ``runtime_of_turn`` and ``runtime_of_work`` raise where the turn or the work can be acted for no more; the text is
    the request's answer.
    """

    def __init__(self, delivery: Delivery, *, runtime_of_turn: RuntimeOfTurn, runtime_of_work: RuntimeOfWork) -> None:
        """Answer through ``delivery``, with nothing asked yet."""
        self._delivery = delivery
        self._runtime_of_turn = runtime_of_turn
        self._runtime_of_work = runtime_of_work
        self._running: dict[asyncio.Task[None], RequestFrame] = {}

    def start(self, rt: SessionRuntime, frame: RequestFrame, frame_id: str) -> None:
        """Act on ``frame`` and answer it when the act ends; ``frame_id`` is its id, as ``act`` was given it."""
        # Started at once, so the act is of the turn or the work as it stands before the next frame is read.
        loop = asyncio.get_running_loop()
        task = asyncio.Task(self._answer(rt, frame, frame_id), loop=loop, eager_start=True)
        self._running[task] = frame
        task.add_done_callback(self._running.pop)

    async def wait_turn_calls_answered(self, turn: int) -> None:
        """Wait until each call ``turn`` made itself is answered; one of open work goes on."""
        await self._wait_answered(
            lambda frame: isinstance(frame, CallFrame) and frame.work_id is ABSENT and frame.turn == turn
        )

    async def wait_asks_answered(self) -> None:
        """Wait until the engine was told the id of each ask now being raised.

        The person may answer an ask before its raise returned, and the engine knows no ask by an id it was not told.
        """
        await self._wait_answered(lambda frame: isinstance(frame, AskFrame))

    async def _wait_answered(self, waited: Callable[[RequestFrame], bool]) -> None:
        tasks = [task for task, frame in self._running.items() if waited(frame)]
        if tasks:
            await asyncio.wait(tasks)

    async def _answer(self, rt: SessionRuntime, frame: RequestFrame, frame_id: str) -> None:
        try:
            answer = await self._act(rt, frame, frame_id)
        except Exception as error:
            # The contract names no type for a refusal. The engine waits for an answer whatever was raised.
            logger.warning("session %s: the engine's %s failed", rt.session.id, frame.type, exc_info=error)
            answer = _failed(frame, str(error) or type(error).__name__)
        try:
            await self._delivery.answer(frame_id, answer)
        except UnsendableFrameError as error:
            await self._delivery.answer(frame_id, _failed(frame, str(error)))

    async def _act(self, rt: SessionRuntime, frame: RequestFrame, frame_id: str) -> RequestAnswer:
        if isinstance(frame, DescribeFrame):
            # It names no turn: the engine asks for definitions inside a turn alone.
            definition = await rt.bridge.describe(frame.name)
            return DescribeResultFrame(name=frame.name, definition=definition.model_dump())
        if frame.work_id is ABSENT:
            runtime = self._runtime_of_turn(rt, frame.turn)
        else:
            runtime = self._runtime_of_work(rt, frame.work_id)
        if isinstance(frame, CallFrame):
            result = await runtime.bridge.call(frame.call_id, frame.name, frame.arguments)
            if result.ok:
                return CallResultFrame(call_id=frame.call_id, ok=True, result=result.result)
            return _failed(frame, result.error or _NO_CAUSE)
        ask_id = await runtime.ask(
            frame.question,
            AnswerFormat(frame.answer_format),
            options=None if frame.options is ABSENT else frame.options,
            schema=None if frame.schema is ABSENT else frame.schema,
            on_expiry="resume",
            frame_id=frame_id,
        )
        return AskRaisedFrame(seq=frame.seq, ask_id=ask_id)


def _failed(frame: RequestFrame, error: str) -> RequestAnswer:
    if isinstance(frame, CallFrame):
        return CallResultFrame(call_id=frame.call_id, ok=False, error=error)
    if isinstance(frame, DescribeFrame):
        return DescribeResultFrame(name=frame.name, error=error)
    return AskRaisedFrame(seq=frame.seq, error=error)


__all__ = ["EngineRequests", "RequestFrame", "RuntimeOfTurn", "RuntimeOfWork"]
