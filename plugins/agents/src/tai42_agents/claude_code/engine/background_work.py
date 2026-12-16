"""The engine's tasks, the works among them, and whose work an agent's act is.

A task is a work where the engine runs it in the background and no tool call waits for it. A work is one
run of its task: an agent resumed under its ``task_id`` is another work.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from claude_agent_sdk import TaskNotificationMessage, TaskStartedMessage, TaskUpdatedMessage

from .protocol import ABSENT, Absent, EngineEvent
from .task_lineage import TaskLineage

_logger: Final = logging.getLogger(__name__)

#: The event of a work's end.
WORK_FINISHED: Final = "background.finished"

_COMPLETED: Final = "completed"


@dataclass(frozen=True, kw_only=True, slots=True)
class Binding:
    """Whose an act is: the turn's, or the open work's ``work_id`` names, ``turn`` then the one that started it."""

    turn: int
    work_id: str | Absent = ABSENT


@dataclass(frozen=True, kw_only=True, slots=True)
class BoundEvent:
    """An event, and whose it is."""

    binding: Binding
    event: EngineEvent


@dataclass(frozen=True, kw_only=True, slots=True)
class Task:
    """One run of a task of the engine's; ``turn`` is the one its work belongs to."""

    task_id: str
    run_id: str
    description: str
    #: The run whose call started this one, ``None`` the main thread's: one read before it, so no chain loops.
    caller_run_id: str | None
    backgrounded: bool
    awaited: bool
    turn: int
    finished: bool = False

    @property
    def is_work(self) -> bool:
        """Whether the run outlives the tool call that started it."""
        return self.backgrounded and not self.awaited

    @property
    def work_id(self) -> str:
        """The id the platform holds the work by."""
        return self.run_id


class EngineTasks:
    """Every task run the engine reported, read from its task messages."""

    def __init__(
        self,
        *,
        lineage: TaskLineage,
        turn_in_flight: Callable[[], Awaitable[int]],
        read_received: Callable[[], Awaitable[None]],
        event_result_max_bytes: int,
        outbox_dir: Path,
    ) -> None:
        """Hold no task.

        ``lineage`` knows the tasks a refused turn started, ``read_received`` returns once every message
        received so far is read, and a result past ``event_result_max_bytes`` is kept whole under ``outbox_dir``.
        """
        self._lineage = lineage
        self._turn_in_flight = turn_in_flight
        self._read_received = read_received
        self._event_result_max_bytes = event_result_max_bytes
        self._outbox_dir = outbox_dir
        self._runs: dict[str, Task] = {}
        self._current_runs: dict[str, str] = {}
        # The refused tasks that run in the background, each until it ends or is taken to be stopped.
        self._refused_works: set[str] = set()
        self._changed = asyncio.Condition()

    async def read(
        self, message: TaskStartedMessage | TaskUpdatedMessage | TaskNotificationMessage, turn_in_flight: int | None
    ) -> list[BoundEvent]:
        """Take a task message, and return the events it makes; ``turn_in_flight`` is ``None`` between turns."""
        if isinstance(message, TaskStartedMessage):
            return await self._start(message, turn_in_flight)
        if isinstance(message, TaskUpdatedMessage):
            return await self._update(message)
        return await self._finish(message)

    async def refuse(self, message: TaskStartedMessage | TaskUpdatedMessage | TaskNotificationMessage) -> None:
        """Take a message of a task the lineage holds as refused, and answer whoever waits for that task."""
        if isinstance(message, TaskNotificationMessage):
            self._refused_works.discard(message.task_id)
        elif _is_backgrounded(message) and not self._lineage.is_undecided(message.task_id):
            # A later start that is still undecided shows that this run is over: the task runs as that start's.
            self._refused_works.add(message.task_id)
        async with self._changed:
            self._changed.notify_all()

    def take_refused_works(self) -> set[str]:
        """The refused tasks that run in the background, each given once: they are to be stopped."""
        works, self._refused_works = self._refused_works, set()
        return works

    def open_work_of(self, task_id: str | None) -> Binding | None:
        """The nearest open work from the task's current run up the runs whose calls started each, ``None`` if none.

        A refused task is of none, whatever the run before the refused one was of.
        """
        return None if self._lineage.is_refused(task_id) else self._open_work_from(self._current_run_of(task_id))

    async def work_of(self, agent_id: str) -> Binding | None:
        """Whose an act of the agent is, once its newest start is refused or admitted: its open work's, else the turn's.

        ``None`` where the session refused the turn the run started in.
        """
        await self._read_received()
        async with self._changed:
            await self._changed.wait_for(lambda: self._is_settled(agent_id))
            if self._lineage.is_refused(agent_id):
                return None
            work = self.open_work_of(agent_id)
        return Binding(turn=await self._turn_in_flight()) if work is None else work

    def open_works(self) -> set[str]:
        """The ids of the works whose end is not read yet."""
        return {task.work_id for task in self._runs.values() if task.is_work and not task.finished}

    async def _start(self, message: TaskStartedMessage, turn_in_flight: int | None) -> list[BoundEvent]:
        data = message.data
        run_id = data.get("run_id")
        if run_id is None:
            raise ValueError(f"the engine started the task {message.task_id} with no run_id")
        caller_run_id = self._current_run_of(self._lineage.task_of(message))
        caller_work = self._open_work_from(caller_run_id)
        turn = turn_in_flight if caller_work is None else caller_work.turn
        if turn is None:
            raise ValueError(f"the engine started the task {message.task_id} in no turn and under no open work")
        task = Task(
            task_id=message.task_id,
            run_id=run_id,
            description=message.description,
            caller_run_id=caller_run_id,
            backgrounded=_is_backgrounded(message),
            awaited=data.get("awaited") is True,
            turn=turn,
        )
        self._current_runs[task.task_id] = run_id
        await self._record(task)
        return [self._started(task)] if task.is_work else []

    async def _update(self, message: TaskUpdatedMessage) -> list[BoundEvent]:
        # A run's end is its notification's to tell: the update that precedes it carries no output.
        if not _is_backgrounded(message):
            return []
        task = self._run_of(message)
        if task.backgrounded or task.awaited or task.finished:
            return []
        task = replace(task, backgrounded=True)
        await self._record(task)
        return [self._started(task)]

    async def _finish(self, message: TaskNotificationMessage) -> list[BoundEvent]:
        if message.data.get("run_id") is None and not self._is_open(message.task_id):
            # Claude Code names the run of every task it started itself: this one an earlier Claude Code left running.
            _logger.warning("a task an earlier Claude Code left running is over: %s", message.summary)
            return []
        task = self._run_of(message)
        if task.finished:
            return []
        if not task.is_work:
            await self._record(replace(task, finished=True))
            return []
        result, result_path = await asyncio.to_thread(
            finished_result, message.data, self._event_result_max_bytes, self._outbox_dir, task.turn, task.work_id
        )
        data: dict[str, Any] = {"work_id": task.work_id, "ok": message.status == _COMPLETED, "result": result}
        if result_path is not None:
            data["result_path"] = result_path
        await self._record(replace(task, finished=True))
        return [
            BoundEvent(
                binding=Binding(turn=task.turn, work_id=task.work_id),
                event=EngineEvent(name=WORK_FINISHED, data=data),
            )
        ]

    async def _record(self, task: Task) -> None:
        async with self._changed:
            self._runs[task.run_id] = task
            self._changed.notify_all()

    def _run_of(self, message: TaskUpdatedMessage | TaskNotificationMessage) -> Task:
        run_id = message.data.get("run_id")
        if run_id not in self._runs:
            raise ValueError(f"the engine reported on a run it never started: task {message.task_id}, run_id {run_id}")
        return self._runs[run_id]

    def _current_run_of(self, task_id: str | None) -> str | None:
        return None if task_id is None else self._current_runs.get(task_id)

    def _open_work_from(self, run_id: str | None) -> Binding | None:
        while run_id is not None:
            task = self._runs[run_id]
            if task.is_work and not task.finished:
                return Binding(turn=task.turn, work_id=task.work_id)
            run_id = task.caller_run_id
        return None

    def _is_settled(self, task_id: str) -> bool:
        if self._lineage.is_undecided(task_id):
            return False
        return self._lineage.is_refused(task_id) or self._runs_now(task_id)

    def _is_open(self, task_id: str) -> bool:
        return any(task.task_id == task_id and task.is_work and not task.finished for task in self._runs.values())

    def _runs_now(self, task_id: str) -> bool:
        return task_id in self._current_runs and not self._runs[self._current_runs[task_id]].finished

    def _started(self, task: Task) -> BoundEvent:
        return BoundEvent(
            binding=self._open_work_from(task.caller_run_id) or Binding(turn=task.turn),
            event=EngineEvent(name="background.started", data={"work_id": task.work_id, "label": task.description}),
        )


def _is_backgrounded(message: TaskStartedMessage | TaskUpdatedMessage) -> bool:
    """Whether the message says that its task runs in the background, as it starts or from now on."""
    facts = message.data if isinstance(message, TaskStartedMessage) else message.patch
    return facts.get("is_backgrounded") is True


def finished_result(
    notification_data: Mapping[str, Any], event_result_max_bytes: int, outbox_dir: Path, turn: int, work_id: str
) -> tuple[str, str | None]:
    """A finished work's output, and the workspace-relative path that holds it whole where it passes the bound."""
    summary: str = notification_data["summary"]
    output_file: str = notification_data["output_file"]
    # Where the summary is an agent's report, the output file is the agent's transcript.
    if notification_data.get("summary_is_report") is True or output_file == "":
        return _text_result(summary, event_result_max_bytes, outbox_dir, turn, work_id)
    with Path(output_file).open("rb") as output:
        content = output.read(event_result_max_bytes + 1)
    text = f"{summary}\n{content.decode(errors='backslashreplace')}"
    if len(content) <= event_result_max_bytes and len(_encoded(text)) <= event_result_max_bytes:
        return text, None
    whole = _whole_result_file(outbox_dir, turn, work_id)
    shutil.copyfile(output_file, whole)
    return _head(text, event_result_max_bytes), _workspace_path(whole, outbox_dir)


def _text_result(
    text: str, event_result_max_bytes: int, outbox_dir: Path, turn: int, work_id: str
) -> tuple[str, str | None]:
    encoded = _encoded(text)
    if len(encoded) <= event_result_max_bytes:
        return text, None
    whole = _whole_result_file(outbox_dir, turn, work_id)
    whole.write_bytes(encoded)
    return _head(text, event_result_max_bytes), _workspace_path(whole, outbox_dir)


def _whole_result_file(outbox_dir: Path, turn: int, work_id: str) -> Path:
    path = outbox_dir / str(turn) / work_id
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _workspace_path(path: Path, outbox_dir: Path) -> str:
    return path.relative_to(outbox_dir.parent).as_posix()


def _encoded(text: str) -> bytes:
    # The engine's text may hold a lone surrogate, which UTF-8 alone refuses.
    return text.encode(errors="surrogatepass")


def _head(text: str, max_bytes: int) -> str:
    """The longest head of ``text``, a longer text than that, of at most ``max_bytes`` and of whole characters."""
    encoded = _encoded(text)
    end = max_bytes
    while encoded[end] & 0xC0 == 0x80:
        end -= 1
    return encoded[:end].decode(errors="surrogatepass")
