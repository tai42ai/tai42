"""The engine's requests to the platform: a call of a tool, a tool's definition, a question to the session's person.

Each is acted on as whoever made it, beside the reading of the next frames, and ends in one answer to its frame: what
the platform gave, or the text of what the runtime refused (``RuntimeRefused``). A request the hold's end cuts
(``HoldEnded``) is answered nothing. A call of a turn the platform ended is answered ended, its act cancelled.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Final

from tai42_contract.agent_kinds import RuntimeRefused, SessionRuntime, TurnRuntime, WorkRuntime
from tai42_contract.interactions.models.formats import AnswerFormat

from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    AskFrame,
    AskRaisedFrame,
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
    ToolPermission,
)
from tai42_agents.claude_code.kind.delivery import Delivery, UnsendableFrameError
from tai42_agents.claude_code.kind.permission_question import permission_question

RequestFrame = CallFrame | DescribeFrame | AskFrame
RequestAnswer = CallResultFrame | DescribeResultFrame | AskRaisedFrame

#: The runtime a turn's own acts go through: the session's for an input's turn, the bound one for the engine's own;
#: ``None`` where the turn runs no more.
RuntimeOfTurn = Callable[[SessionRuntime, int], SessionRuntime | TurnRuntime | None]
#: The runtime bound to an open work; the platform's refusal where it cannot be bound.
RuntimeOfWork = Callable[[SessionRuntime, str], WorkRuntime]

_NO_CAUSE: Final = "the platform gave no cause"


class EngineRequests:
    """The requests of one hold's engine that are being acted on."""

    def __init__(self, delivery: Delivery, *, runtime_of_turn: RuntimeOfTurn, runtime_of_work: RuntimeOfWork) -> None:
        """Answer through ``delivery``, with nothing asked yet."""
        self._delivery = delivery
        self._runtime_of_turn = runtime_of_turn
        self._runtime_of_work = runtime_of_work
        # Each act's frame and that frame's id.
        self._running: dict[asyncio.Task[None], tuple[RequestFrame, str]] = {}

    def start(self, rt: SessionRuntime, frame: RequestFrame, frame_id: str) -> None:
        """Act on ``frame`` and answer it when the act ends; ``frame_id`` is its id, as ``act`` was given it.

        The act is of the turn or the work as it stands before the next frame is read.
        """
        task = self._delivery.act_beside(frame_id, self._answer(rt, frame, frame_id))
        self._running[task] = (frame, frame_id)
        task.add_done_callback(self._running.pop)

    async def wait_turn_calls_answered(self, turn: int) -> None:
        """Wait until each call ``turn`` made itself is answered; one of open work goes on."""
        await self._wait_answered(lambda frame: _is_own_call(frame, turn))

    async def end_turn_calls(self, turn: int) -> None:
        """Answer each call ``turn`` made itself, now that the platform ended the turn, and wait for its end no more.

        The platform's own call runs on to its end; one of open work is answered as before.
        """
        calls = [(task, frame, asked) for task, (frame, asked) in self._running.items() if _is_own_call(frame, turn)]
        for task, frame, asked in calls:
            await self._delivery.answer(asked, _failed(frame, _turn_ended(turn)))
            # Cancelled once answered: a cancel inside the act's own write would cut its frame short.
            task.cancel()

    async def wait_asks_answered(self) -> None:
        """Wait until the engine was told the id of each ask now being raised.

        The person may answer an ask before its raise returned, and the engine knows no ask by an id it was not told.
        """
        await self._wait_answered(lambda frame: isinstance(frame, AskFrame))

    async def _wait_answered(self, waited: Callable[[RequestFrame], bool]) -> None:
        tasks = [task for task, (frame, _) in self._running.items() if waited(frame)]
        if tasks:
            await asyncio.wait(tasks)

    async def _answer(self, rt: SessionRuntime, frame: RequestFrame, frame_id: str) -> None:
        try:
            answer = await self._act(rt, frame, frame_id)
        except RuntimeRefused as refused:
            answer = _failed(frame, str(refused))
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
            if runtime is None:
                return _failed(frame, _turn_ended(frame.turn))
        else:
            runtime = self._runtime_of_work(rt, frame.work_id)
        if isinstance(frame, CallFrame):
            result = await runtime.bridge.call(frame.call_id, frame.name, frame.arguments)
            if result.ok:
                return CallResultFrame(call_id=frame.call_id, ok=True, result=result.result)
            return _failed(frame, result.error or _NO_CAUSE)
        asked = frame.question
        ask_id = await runtime.ask(
            await permission_question(asked) if isinstance(asked, ToolPermission) else asked,
            AnswerFormat(frame.answer_format),
            options=None if frame.options is ABSENT else frame.options,
            schema=None if frame.schema is ABSENT else frame.schema,
            on_expiry="resume",
            frame_id=frame_id,
        )
        return AskRaisedFrame(seq=frame.seq, ask_id=ask_id)


def _is_own_call(frame: RequestFrame, turn: int) -> bool:
    return isinstance(frame, CallFrame) and frame.work_id is ABSENT and frame.turn == turn


def _turn_ended(turn: int) -> str:
    return f"turn {turn} ended"


def _failed(frame: RequestFrame, error: str) -> RequestAnswer:
    if isinstance(frame, CallFrame):
        return CallResultFrame(call_id=frame.call_id, ok=False, error=error)
    if isinstance(frame, DescribeFrame):
        return DescribeResultFrame(name=frame.name, error=error)
    return AskRaisedFrame(seq=frame.seq, error=error)


__all__ = ["EngineRequests", "RequestFrame", "RuntimeOfTurn", "RuntimeOfWork"]
