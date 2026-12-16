"""Whose a task's messages are: the task each is of, and the tasks whose acts are no turn's and no work's."""

from __future__ import annotations

from collections import Counter

from claude_agent_sdk import AssistantMessage, Message, TaskStartedMessage, ToolResultBlock, ToolUseBlock, UserMessage

from .engine_turns import Held
from .message_table import TaskMessage, TurnMessage


class TaskLineage:
    """Every task Claude Code started, by the tool use that started it, and those a refused turn started."""

    def __init__(self) -> None:
        """Know no task."""
        # An agent's messages name the tool use that started it, a resumed agent's the first one.
        self._tasks_by_tool_use: dict[str, str] = {}
        # By tool use, the task whose message made the call, ``None`` the main thread's, until its result is read.
        self._callers: dict[str, str | None] = {}
        # By the tool use of a start, the task whose call made it.
        self._starters: dict[str, str | None] = {}
        self._refused: set[str] = set()
        # By task, its starts read and neither refused nor admitted yet.
        self._undecided: Counter[str] = Counter()

    def read_calls(self, message: Message) -> None:
        """Learn whose each tool call the message makes is, and forget each call it answers, as it is read."""
        if isinstance(message, AssistantMessage):
            caller = self.task_of(message)
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    self._callers[block.id] = caller
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    # A result may answer a call made before this subprocess's first message.
                    self._callers.pop(block.tool_use_id, None)

    def read_start(self, message: TaskStartedMessage) -> None:
        """Learn the task of a tool use and whose call started it, as the start is read; then it is decided once."""
        self._undecided[message.task_id] += 1
        if message.tool_use_id is not None:
            self._tasks_by_tool_use[message.tool_use_id] = message.task_id
            self._starters[message.tool_use_id] = self._callers.get(message.tool_use_id)

    def task_of(self, message: Held) -> str | None:
        """The task ``message`` is of; a start is of the task whose call started it, none for a call read of none."""
        if isinstance(message, TaskStartedMessage):
            return None if message.tool_use_id is None else self._starters.get(message.tool_use_id)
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

    def is_undecided(self, task_id: str | None) -> bool:
        """Whether a start of the task was read that is neither refused nor admitted yet: its turn is held."""
        return task_id is not None and self._undecided[task_id] > 0
