"""Whose a task's messages are: the task each is of, and the tasks whose acts are no turn's and no work's."""

from __future__ import annotations

from collections import Counter

from claude_agent_sdk import TaskStartedMessage

from .engine_turns import Held
from .message_table import TaskMessage, TurnMessage


class TaskLineage:
    """Every task Claude Code started, by the tool use that started it, and those a refused turn started."""

    def __init__(self) -> None:
        """Know no task."""
        # An agent's messages name the tool use that started it, a resumed agent's the first one.
        self._tasks_by_tool_use: dict[str, str] = {}
        self._refused: set[str] = set()
        # By task, its starts read and neither refused nor admitted yet.
        self._undecided: Counter[str] = Counter()

    def read_start(self, message: TaskStartedMessage) -> None:
        """Learn the task of a tool use, as its start is read; the start is then refused or admitted, once."""
        self._undecided[message.task_id] += 1
        if message.tool_use_id is not None:
            self._tasks_by_tool_use[message.tool_use_id] = message.task_id

    def task_of(self, message: Held) -> str | None:
        """The task ``message`` is of; a start is of the task whose agent made it, where there is one."""
        if isinstance(message, TaskStartedMessage):
            return message.data.get("parent_task_id")
        if isinstance(message, TaskMessage):
            return message.task_id
        tool_use_id = message.parent_tool_use_id if isinstance(message, TurnMessage) else None
        return None if tool_use_id is None else self._tasks_by_tool_use.get(tool_use_id)

    def refuse(self, task_id: str) -> None:
        """Take the task as started in a turn the session refused, until it is admitted."""
        self._undecided[task_id] -= 1
        self._refused.add(task_id)

    def admit(self, task_id: str) -> None:
        """Take the task as started in no refused turn; one refused before was resumed in another."""
        self._undecided[task_id] -= 1
        self._refused.discard(task_id)

    def is_refused(self, task_id: str | None) -> bool:
        """Whether the newest of the task's starts that were refused or admitted was refused."""
        return task_id in self._refused

    def is_undecided(self, task_id: str) -> bool:
        """Whether a start of the task was read that is neither refused nor admitted yet: its turn is held."""
        return self._undecided[task_id] > 0
