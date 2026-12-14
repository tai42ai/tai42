"""The engine's conversation commands, run in a session to their end."""

from __future__ import annotations

import shlex

from tai42_contract.sandbox import SessionSandbox

from tai42_agents.claude_code.engine.commands import ENGINE_COMMAND, Command
from tai42_agents.claude_code.kind.home import run_engine_command


class ConversationCommandError(Exception):
    """A conversation command failed, or its output is none it prints; the text names the command."""


class CommandExitError(ConversationCommandError):
    """A conversation command ended with the non-zero ``exit_code``, having written ``stderr``."""

    def __init__(self, command: str, exit_code: int, stderr: str) -> None:
        """Take the command as a shell line, its exit status and its error output."""
        super().__init__(f"{command} failed ({exit_code}): {stderr}")
        self.exit_code = exit_code
        self.stderr = stderr


async def run_conversation_command(
    sandbox: SessionSandbox, home: str, command: Command, *arguments: str, timeout_seconds: float
) -> str:
    """What the command printed, the line's end apart; the engine's code stands in the session's ``home``.

    Raises ``ConversationCommandError``, and the sandbox's own error, the command's deadline among them, as it is.
    """
    result = await run_engine_command(sandbox, home, command, *arguments, timeout_seconds=timeout_seconds)
    ran = shlex.join([*ENGINE_COMMAND, command, *arguments])
    if result.output_truncated:
        raise ConversationCommandError(
            f"the output of {ran} passed the sandbox exec bound; set "
            "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES under TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES"
        )
    if result.exit_code != 0:
        raise CommandExitError(ran, result.exit_code, result.stderr.strip())
    return result.stdout.removesuffix("\n")


def unreadable_output(command: Command, output: str) -> ConversationCommandError:
    """The error of a command that ended well and printed what it never does."""
    return ConversationCommandError(f"the engine's {command} printed {output!r}")
