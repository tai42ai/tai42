"""The engine as a case's script plays it."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from engine.conversation_files import CONVERSATION_ID_FILE
from engine.error_codes import ErrorCode
from engine.protocol import (
    ABSENT,
    Absent,
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    CallFrame,
    CallResultFrame,
    CredentialsFrame,
    DescribeFrame,
    DescribeResultFrame,
    EngineEvent,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FiguresFrame,
    FrameError,
    KeptDownFrame,
    RewindFrame,
    RewindResultFrame,
    ShutdownResultFrame,
    StartFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)

from tai42_e2e_fixtures.scripted_engine.connection import Connection
from tai42_e2e_fixtures.scripted_engine.delivery import Delivery
from tai42_e2e_fixtures.scripted_engine.received import ReceivedFrames


class ScriptedEngine:
    """The engine's side of the protocol, one method per act.

    A frame sent is kept and presented to every later relay until the holder answers it, whatever the
    script does meanwhile. A ``turn``, a ``credentials``, an ``interrupt`` and an ``answer`` are replied to
    with ``taken`` as they arrive. A shutdown cancels the script and ends the open
    turn; a script that outlives its cancel keeps the daemon up.
    """

    def __init__(
        self,
        *,
        home: Path,
        engine_id: str,
        start: StartFrame,
        delivery: Delivery,
        received: ReceivedFrames,
        connection: Connection,
    ) -> None:
        """Bind the script's acts to the daemon's parts."""
        #: The engine's home, the directory of its socket, its lock and its state.
        self.home = home
        #: The name of this life in every frame id.
        self.engine_id = engine_id
        #: The frame this life was started with.
        self.start = start
        self._delivery = delivery
        self._received = received
        self._connection = connection

    # --- What the holder sends of itself ----------------------------------------------------

    async def next_turn(self) -> TurnFrame:
        """The next turn the holder sends."""
        return await self._received.turns.get()

    async def next_credentials(self) -> CredentialsFrame:
        """The next ``credentials`` frame the holder sends."""
        return await self._received.credentials.get()

    async def interrupted(self, turn: int) -> None:
        """Return once the holder has stopped the turn."""
        await self._received.interrupts[turn].wait()

    # --- A rewind ---------------------------------------------------------------------------

    async def next_rewind(self) -> RewindFrame:
        """The next rewind the holder asks for.

        What the act leaves on the home, its record and the conversation's cut, is the script's to write.
        """
        return await self._received.rewinds.get()

    def finish_rewind(self, rewind: RewindFrame, *, files_restored: bool) -> None:
        """Answer the rewind as done."""
        self._delivery.reply(rewind, RewindResultFrame(id=rewind.id, files_restored=files_restored))

    def refuse_rewind(self, rewind: RewindFrame, message: str) -> None:
        """Answer the rewind as refused, ``message`` one of the texts the engine's own rewind refuses with."""
        error = FrameError(code=ErrorCode.REWIND_REFUSED, message=message)
        self._delivery.reply(rewind, RewindResultFrame(id=rewind.id, error=error))

    # --- A turn -----------------------------------------------------------------------------

    def send_event(self, turn: int, name: str, data: dict[str, Any], *, work_id: str | Absent = ABSENT) -> None:
        """Send an event of the turn, or of the open work ``work_id`` names."""
        event = EngineEvent(name=name, data=data)
        self._delivery.send(lambda seq: EventFrame(seq=seq, turn=turn, work_id=work_id, event=event))

    def send_figures(
        self, turn: int, *, input_tokens: int | None, output_tokens: int | None, cost_usd: float | None
    ) -> None:
        """Send one result's figures."""
        self._delivery.send(
            lambda seq: FiguresFrame(
                seq=seq, turn=turn, input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost_usd
            )
        )

    async def end_turn(self, turn: int, *, origin_kind: str | Absent | None = ABSENT) -> None:
        """Send the turn's last frame, and return once the holder acknowledged it."""
        done = self._delivery.send(lambda seq: TurnDoneFrame(seq=seq, turn=turn, origin_kind=origin_kind))
        await self._received.answer_to(done.seq)

    async def open_turn(self, kind: str | None) -> TurnOpenedFrame | None:
        """Ask for the number of a turn the engine originated.

        ``None`` where a ``turn`` of the holder's crossed the request, which is then the next turn.
        """
        asked = self._delivery.send(lambda seq: EngineTurnFrame(seq=seq, kind=kind))
        return await self._received.answer_to(asked.seq)

    # --- What the engine asks of the platform -----------------------------------------------

    async def ask(
        self,
        turn: int,
        question: str,
        *,
        answer_format: str,
        options: list[str] | Absent = ABSENT,
        schema: dict[str, Any] | Absent = ABSENT,
        work_id: str | Absent = ABSENT,
    ) -> AskRaisedFrame:
        """Raise a question; what comes back is the platform's id of it, or its refusal."""
        asked = self._delivery.send(
            lambda seq: AskFrame(
                seq=seq,
                turn=turn,
                work_id=work_id,
                question=question,
                answer_format=answer_format,
                options=options,
                schema=schema,
            )
        )
        return await self._received.answer_to(asked.seq)

    async def answer(self, ask_id: str) -> AnswerFrame:
        """The end of the question the platform raised under ``ask_id``."""
        return await self._received.answers[ask_id]

    async def call(
        self, turn: int, name: str, arguments: dict[str, Any], *, work_id: str | Absent = ABSENT
    ) -> CallResultFrame:
        """Call a platform tool, and return its end."""
        call_id = str(uuid.uuid4())
        called = self._delivery.send(
            lambda seq: CallFrame(seq=seq, turn=turn, work_id=work_id, call_id=call_id, name=name, arguments=arguments)
        )
        return await self._received.answer_to(called.seq)

    async def describe(self, name: str) -> DescribeResultFrame:
        """Ask for a platform tool's definition."""
        asked = self._delivery.send(lambda seq: DescribeFrame(seq=seq, name=name))
        return await self._received.answer_to(asked.seq)

    async def fail(self, code: str, message: str) -> None:
        """Fail the session with no turn open, and return once the holder acknowledged it."""
        failed = self._delivery.send(lambda seq: FailFrame(seq=seq, code=code, message=message))
        await self._received.answer_to(failed.seq)

    # --- The conversation's id on the home --------------------------------------------------

    def store_conversation(self, conversation_id: str) -> None:
        """Store the id the engine reports of the conversation it serves, which the next life resumes.

        It is reported after a turn's query, so a life that took no turn has none to store.
        """
        if not self._received.took_a_turn:
            raise RuntimeError("an engine that took no turn knows no conversation's id")
        (self.home / CONVERSATION_ID_FILE).write_text(conversation_id, encoding="utf-8")

    def forget_conversation(self) -> None:
        """Remove the stored id, as the stored conversation's end does; the next one is a new conversation."""
        (self.home / CONVERSATION_ID_FILE).unlink(missing_ok=True)

    # --- The shutdown, where the engine does not end with it --------------------------------

    def answer_shutdown(self, errors: list[FrameError]) -> None:
        """Answer the shutdown asked for with the steps that failed, for a script that then keeps the daemon up."""
        for shutdown in self._received.shutdowns:
            self._delivery.reply(shutdown, ShutdownResultFrame(id=shutdown.id, errors=errors))

    # --- The connection, where a case breaks it ---------------------------------------------

    def write_raw(self, data: bytes) -> None:
        """Write bytes to the joined relay that need be no frame."""
        self._connection.write_raw(data)

    def end_connection(self) -> None:
        """End the joined relay's connection."""
        self._connection.end()

    def lose_next(self, kind: type[KeptDownFrame]) -> None:
        """End the connection as the next frame of ``kind`` arrives, the frame unread and not taken."""
        self._connection.lose_next(kind)
