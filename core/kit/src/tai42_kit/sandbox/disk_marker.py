"""The marker a persistent session's two disks carry: the commands that write and read it, and what a read means.

A first create writes the session's workspace key as the marker of each disk; a create over kept
disks reads both before anything else runs in the compute, and a disk whose marker is missing or
names another key is not the session's own. Each command is one ``sh -c`` over the markers' paths,
run in the compute as it stands. They need the ``head`` command.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from tai42_contract.sandbox import ExecResult, SandboxDiskLostError, SandboxError

from tai42_kit.sandbox.session_marker import marker_path

# The disks in the order their markers are written, read and judged.
_DISKS: tuple[Literal["workspace", "home"], ...] = ("workspace", "home")

_WRITE_SCRIPT = 'v="$1"; shift; for p; do printf "%s\\n" "$v" > "$p" || exit 1; done'

# One output line per path: the file's first line, empty where there is no file. In a directory that
# cannot be searched no file can be seen, so there the read fails.
_READ_SCRIPT = (
    'for p; do d="${p%/*}"; if [ -e "$p" ]; then l=$(head -n 1 "$p") || exit 1; printf "%s\\n" "$l"; '
    'elif [ -d "$d" ] && [ ! -x "$d" ]; then printf "%s: cannot be searched\\n" "$d" >&2; exit 1; '
    "else echo; fi; done"
)

# The scripts' ``$0``, the name their shell's own error lines carry.
_SCRIPT_NAME = "tai-marker"


def disk_marker_paths(*, workspace_path: str, home_path: str) -> tuple[str, str]:
    """The markers' paths on the disks mounted at ``workspace_path`` and ``home_path``, the workspace's first."""
    return marker_path(workspace_path), marker_path(home_path)


def marker_write_command(workspace_key: str, paths: Sequence[str]) -> list[str]:
    """The argv that writes ``workspace_key`` as the one line of each of ``paths``; non-zero where a write fails."""
    return ["sh", "-c", _WRITE_SCRIPT, _SCRIPT_NAME, workspace_key, *paths]


def marker_read_command(paths: Sequence[str]) -> list[str]:
    """The argv that prints one line per path of ``paths``; non-zero where a file there cannot be read."""
    return ["sh", "-c", _READ_SCRIPT, _SCRIPT_NAME, *paths]


def check_markers_written(result: ExecResult, *, session_id: str) -> None:
    """Raise :class:`~tai42_contract.sandbox.SandboxError` where the write command of ``session_id`` failed."""
    _check_succeeded(result, act="write", session_id=session_id)


def check_markers_read(result: ExecResult, *, session_id: str, workspace_key: str) -> None:
    """Refuse the disks of ``session_id`` where the read command's ``result`` is not ``workspace_key`` on each.

    The first disk that is not the session's own, the workspace before the home, raises
    :class:`~tai42_contract.sandbox.SandboxDiskLostError`; an empty line is no marker. A command that
    failed, or an output that is not one whole line per disk, is a
    :class:`~tai42_contract.sandbox.SandboxError` and never a missing marker.
    """
    _check_succeeded(result, act="read", session_id=session_id)
    # Only a newline ends a line: a marker the session rewrote may hold any other separator.
    *lines, rest = result.stdout.split("\n")
    if rest or len(lines) != len(_DISKS):
        raise SandboxError(
            f"the disk marker read of sandbox session {session_id} did not print one line for each of"
            f" its {len(_DISKS)} disks"
        )
    for disk, marker_id in zip(_DISKS, lines, strict=True):
        if marker_id != workspace_key:
            raise SandboxDiskLostError(disk, marker_id or None)


def _check_succeeded(result: ExecResult, *, act: Literal["write", "read"], session_id: str) -> None:
    if result.exit_code != 0:
        raise SandboxError(
            f"the disk marker {act} of sandbox session {session_id} failed with exit code"
            f" {result.exit_code}: {result.stderr.strip()}"
        )
