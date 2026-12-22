"""Which run of a task each message is of, and which runs a refused turn started.

A task runs again under its id where its agent is resumed, so what is known is known of a run.
"""

from __future__ import annotations

from claude_agent_sdk import AssistantMessage, Message, TaskStartedMessage, ToolResultBlock, ToolUseBlock, UserMessage

from .message_table import TaskMessage, TurnMessage


class TaskLineage:
    """Every run Claude Code started, by the tool use that started it, and those a refused turn started."""

    def __init__(self) -> None:
        """Know no run."""
        # An agent's messages name the tool use that started it, a resumed agent's the first one.
        self._tasks_by_tool_use: dict[str, str] = {}
        # By task, the run whose start was read last: one starts only once the one before has ended.
        self._newest_runs: dict[str, str] = {}
        # By tool use, the run whose message made the call, ``None`` the main thread's, until its result is read.
        self._callers: dict[str, str | None] = {}
        # By the tool use of a start, the run whose call made it.
        self._starters: dict[str, str | None] = {}
        self._refused: set[str] = set()

    def read_calls(self, message: Message) -> None:
        """Learn whose each tool call the message makes is, and forget each call it answers, as it is read."""
        if isinstance(message, AssistantMessage):
            caller = self.run_of(message)
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    self._callers[block.id] = caller
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    # A result may answer a call made before this subprocess's first message.
                    self._callers.pop(block.tool_use_id, None)

    def read_start(self, message: TaskStartedMessage) -> None:
        """Learn the run and whose call started it, as the start is read."""
        run_id = message.data.get("run_id")
        if run_id is None:
            raise ValueError(f"the engine started the task {message.task_id} with no run_id")
        self._newest_runs[message.task_id] = run_id
        if message.tool_use_id is not None:
            self._tasks_by_tool_use[message.tool_use_id] = message.task_id
            self._starters[message.tool_use_id] = self._callers.get(message.tool_use_id)

    def run_of(self, message: Message) -> str | None:
        """The run ``message`` is of, as it is read; a start is of the run whose call started it.

        ``None`` for the main thread's, for a call read of none, and for a task of an earlier Claude Code's.
        """
        if isinstance(message, TaskStartedMessage):
            return None if message.tool_use_id is None else self._starters.get(message.tool_use_id)
        if isinstance(message, TaskMessage):
            return message.data.get("run_id")
        tool_use_id = message.parent_tool_use_id if isinstance(message, TurnMessage) else None
        return None if tool_use_id is None else self.newest_run_of(self._tasks_by_tool_use.get(tool_use_id))

    def newest_run_of(self, task_id: str | None) -> str | None:
        """The run of the task whose start was read last, ``None`` where none was."""
        return None if task_id is None else self._newest_runs.get(task_id)

    def refuse(self, start: TaskStartedMessage) -> None:
        """Take the run as started in a turn the session refused."""
        self._refused.add(start.data["run_id"])

    def is_refused(self, run_id: str | None) -> bool:
        """Whether the run was started in a turn the session refused."""
        return run_id in self._refused
