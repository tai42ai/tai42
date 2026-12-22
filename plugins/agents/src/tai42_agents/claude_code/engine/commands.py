"""The commands of the engine's code, each run by ``ENGINE_COMMAND``, as both sides spell them."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from .env_prefix import ENV_PREFIX

#: What every command starts with, run from the engine's home, where the engine's code is.
ENGINE_COMMAND: Final = ("python3", "-m", "engine.tai_engine")

#: The variable every command is given the session's workspace in: the sandbox's absolute root of it.
WORKSPACE_VARIABLE: Final = f"{ENV_PREFIX}WORKSPACE"


class Command(StrEnum):
    """A command, as the holder runs it and the entry module reads it."""

    #: Bring a daemon up on the engine's home.
    START = "start"
    #: Relay between this process's stdio and the daemon.
    ATTACH = "attach"
    #: Pay what an ended daemon left owed on the home.
    SETTLE = "settle"
    #: ``<turn>``, or ``WHOLE_CONVERSATION``: copy the conversation into its store. Prints
    #: ``<the copy's id> <its bytes> <its project's directory>``, or nothing where there is nothing to copy.
    FORK = "fork"
    #: ``<the copy's id> <offset> <length>``: print those bytes of the copy in base64.
    FORK_READ = "fork-read"
    #: ``<turn>``: print the ``RewindState`` of the rewind to before it.
    REWIND_STATE = "rewind-state"


#: What ``Command.FORK`` is given for the conversation as it stands.
WHOLE_CONVERSATION: Final = "all"

#: The exit status of a fork, a read of its copy or a rewind's state that failed; its stderr is the text a person reads.
EXIT_FAILED: Final = 1


class RewindState(StrEnum):
    """How far the rewind to before a turn got."""

    #: The conversation is cut, the files restored with it.
    DONE_WITH_FILES = "done true"
    #: The conversation is cut, the files left as they were.
    DONE_WITHOUT_FILES = "done false"
    #: The conversation may be cut already, and the files may have moved.
    PENDING = "pending"
    #: Nothing moved.
    NONE = "none"
