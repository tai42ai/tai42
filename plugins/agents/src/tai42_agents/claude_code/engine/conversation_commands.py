"""The commands that copy a conversation and read a rewind of it, beside the daemon or after its end.

Each runs to its end: its name, what it prints, and what it leaves on the session's home, as it and the one who
runs it both spell them.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class ConversationCommand(StrEnum):
    """A command, the word after ``python3 -m engine.tai_engine``."""

    #: ``<turn>``, or ``WHOLE_CONVERSATION``: copy the conversation into ``COPY_STORE``. Prints
    #: ``<the copy's id> <its bytes> <its project's directory>``, or nothing where there is nothing to copy.
    FORK = "fork"
    #: ``<the copy's id> <offset> <length>``: print those bytes of the copy in base64.
    FORK_READ = "fork-read"
    #: ``<turn>``: print the ``RewindState`` of the rewind to before it.
    REWIND_STATE = "rewind-state"


class RewindState(StrEnum):
    """How far the rewind to before a turn got."""

    #: The conversation is cut, the files restored with it.
    DONE_WITH_FILES = "done true"
    #: The conversation is cut, the files left as they were.
    DONE_WITHOUT_FILES = "done false"
    #: The conversation is not cut, and the files may have moved.
    PENDING = "pending"
    #: Nothing moved.
    NONE = "none"


#: What ``ConversationCommand.FORK`` is given for the conversation as it stands.
WHOLE_CONVERSATION: Final = "all"

#: The exit status of a command that could not do its act; its stderr is the text a person reads.
EXIT_FAILED: Final = 1

#: The directory of the engine's home that a copy is born in.
COPY_STORE: Final = "fork"

#: The file of the engine's home that holds the id of the conversation Claude Code goes on with.
CONVERSATION_ID_FILE: Final = "sdk-session-id"

#: The directory of the session's home that holds a directory of transcripts for each project.
TRANSCRIPTS_DIRECTORY: Final = ".claude/projects"
