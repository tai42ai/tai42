"""What is done inside a published app's sandbox: its folder filled, its start run, looked at and ended.

Each act is one or two commands of a running session. Which act comes when is the caller's.
"""

from __future__ import annotations

import posixpath
from collections.abc import Sequence
from typing import Final

from tai42_contract.sandbox import SandboxError, SessionSandbox
from tai42_kit.sandbox.port_stream import PortBackend, PortClosedError

from tai42_skeleton.publications.app_lanes import START_LOG_PATH

#: The file a start's process group is recorded in, below the sandbox's workspace.
START_PID_PATH: Final = ".tai42/start.pid"

_COMMAND_SECONDS: Final = 60

# ``$1`` is the group's file, ``$2`` the log, ``$3`` the start command. The inner shell leads a session of its own,
# so its pid is the group's id, recorded before this command ends. The start holds none of this command's output,
# which would keep it from ending.
_START: Final = """\
mkdir -p "$(dirname "$1")" "$(dirname "$2")" || exit
setsid sh -c '
  echo "$$" > "$1" || exit
  exec < /dev/null >> "$2" 2>&1 || exit
  sh -c "$3" &
' sh "$1" "$2" "$3" || exit
"""

# Prints a word where the recorded group has a process; a sandbox no start was run in has no record.
_LOOK_AT_START: Final = """\
[ -e "$1" ] || exit 0
read -r group < "$1" || exit
if kill -0 -"$group" 2> /dev/null; then echo running; fi
"""

# Ends once the group has no process left, so nothing of it still holds the port.
_END_START: Final = """\
[ -e "$1" ] || exit 0
read -r group < "$1" || exit
kill -KILL -"$group" 2> /dev/null
while kill -0 -"$group" 2> /dev/null; do sleep 0.05; done
"""


async def fill_folder(session: SessionSandbox, path: str, tar: bytes, *, held_path: str | None) -> None:
    """Put a version's files, ``tar``, at the workspace's folder ``path``, and nothing else there.

    ``held_path`` is the folder of the version that stood before, removed too; ``None`` where none did.
    """
    folders = {path} if held_path is None else {path, held_path}
    await _run(session, ["rm", "-rf", "--", *sorted(folders)], failed="the app's folder could not be removed")
    await session.put_file(path, tar, directory=True)


async def run_start(session: SessionSandbox, path: str, command: str) -> None:
    """Run the shell line ``command`` in the workspace's folder ``path``, detached, its process group recorded.

    Returns once it runs, whatever becomes of it after; what it writes is appended to the start's log.
    """
    await _run(
        session,
        ["sh", "-c", _START, "sh", _absolute(session, START_PID_PATH), _absolute(session, START_LOG_PATH), command],
        cwd=path,
        failed="the app's start command could not be run",
    )


async def start_is_running(session: SessionSandbox) -> bool:
    """Whether a process of the last start's group still runs."""
    said = await _run(
        session,
        ["sh", "-c", _LOOK_AT_START, "sh", START_PID_PATH],
        failed="the app's start could not be looked at",
    )
    return said != ""


async def end_start(session: SessionSandbox) -> None:
    """End every process of the last start's group, and return once none is left; none running is no error."""
    await _run(
        session,
        ["sh", "-c", _END_START, "sh", START_PID_PATH],
        failed="the app's start could not be ended",
    )


async def port_answers(session: SessionSandbox, port: int) -> bool:
    """Whether something listens on ``port`` in the sandbox, by one connection opened and closed.

    Raises:
        httpcore.ConnectError: The connection's relay could not be run in the sandbox.
    """
    try:
        connection = await PortBackend(session).connect_tcp("127.0.0.1", port)
    except PortClosedError:
        return False
    await connection.aclose()
    return True


def _absolute(session: SessionSandbox, path: str) -> str:
    return posixpath.join(session.workspace_path, path)


async def _run(session: SessionSandbox, argv: Sequence[str], *, failed: str, cwd: str | None = None) -> str:
    """Run ``argv`` to its end and return its output; one that fails raises, opening with ``failed``."""
    ran = await session.exec(argv, cwd=cwd, timeout_seconds=_COMMAND_SECONDS)
    if ran.exit_code != 0:
        raise SandboxError(f"{failed}: {ran.stderr.strip() or f'status {ran.exit_code}'}")
    return ran.stdout


__all__ = [
    "START_PID_PATH",
    "end_start",
    "fill_folder",
    "port_answers",
    "run_start",
    "start_is_running",
]
