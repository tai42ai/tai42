"""The engine's conversation commands, run in a session to their end."""

from __future__ import annotations

import shlex

from pydantic import SecretStr
from tai42_contract.sandbox import SessionSandbox

from tai42_agents.claude_code.declaration import ENGINE_HOME, HOME_PATH
from tai42_agents.claude_code.engine.conversation_commands import ConversationCommand
from tai42_agents.claude_code.kind.home import ENGINE_COMMAND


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
    sandbox: SessionSandbox, command: ConversationCommand, *arguments: str, timeout_seconds: float
) -> str:
    """What the command printed, the line's end apart; the engine's code stands in the session.

    Raises ``ConversationCommandError``, and the sandbox's own error, the command's deadline among them, as it is.
    """
    argv = [*ENGINE_COMMAND, command.value, *arguments]
    result = await sandbox.exec(
        argv, cwd=ENGINE_HOME, env={"HOME": SecretStr(HOME_PATH)}, timeout_seconds=timeout_seconds
    )
    if result.output_truncated:
        raise ConversationCommandError(
            f"the output of {shlex.join(argv)} passed the sandbox exec bound; set "
            "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES under TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES"
        )
    if result.exit_code != 0:
        raise CommandExitError(shlex.join(argv), result.exit_code, result.stderr.strip())
    return result.stdout.removesuffix("\n")


def unreadable_output(command: ConversationCommand, output: str) -> ConversationCommandError:
    """The error of a command that ended well and printed what it never does."""
    return ConversationCommandError(f"the engine's {command} printed {output!r}")
