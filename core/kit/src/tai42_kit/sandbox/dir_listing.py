"""A workspace directory listed: the kind each entry is reported as, and the listing by a command run in the compute.

The kind is one rule on every provider: a directory is ``dir``, every other entry (a file, a link, a device) is
``file``. The command needs ``find`` and ``stat`` in the image, coreutils' and findutils' or busybox's.
"""

from __future__ import annotations

import stat
from datetime import UTC, datetime

from tai42_contract.sandbox import ExecResult, SandboxDirEntry, SandboxDirEntryKind, SandboxError

# Name, mode in hexadecimal, bytes, modification time in epoch seconds. The mode, since ``stat`` translates its word
# for an entry's type.
_ENTRY_FORMAT = "%n|%f|%s|%Y"


def dir_entry_kind(mode: int) -> SandboxDirEntryKind:
    """The kind a listing reports for an entry of ``mode``, its own and not a link's target's."""
    return "dir" if stat.S_ISDIR(mode) else "file"


def list_dir_command(path: str) -> list[str]:
    """The command whose result :func:`listed_entries` reads: each entry of the absolute directory ``path``."""
    each = ["-exec", "stat", "-c", _ENTRY_FORMAT, "{}", "+"]
    return ["find", path, "-mindepth", "1", "-maxdepth", "1", *each]


def listed_entries(result: ExecResult, *, path: str) -> list[SandboxDirEntry]:
    """The entries of ``path`` as its :func:`list_dir_command` gave them, in the command's order.

    A command that failed, or whose output was cut at the exec output bound, raises :class:`SandboxError`: what it
    gave is not the directory.
    """
    if result.output_truncated:
        raise SandboxError(f"the listing of {path!r} passes the exec output bound")
    if result.exit_code != 0:
        raise SandboxError(f"the listing of {path!r} failed (exit {result.exit_code}): {result.stderr.strip()}")
    # A name may hold the separator or a newline but no slash, so each record begins at the directory's own path.
    directory = path.rstrip("/") + "/"
    first, *records = f"\n{result.stdout}".split(f"\n{directory}")
    if first.strip("\n"):
        raise SandboxError(f"the listing of {path!r} is not its command's output: {first!r}")
    return [_entry(record.removesuffix("\n"), path=path) for record in records]


def _entry(record: str, *, path: str) -> SandboxDirEntry:
    try:
        name, mode, size, modified = record.rsplit("|", 3)
        return SandboxDirEntry(
            name=name,
            kind=dir_entry_kind(int(mode, 16)),
            bytes=int(size),
            modified_at=datetime.fromtimestamp(int(modified), UTC),
        )
    except (ValueError, OverflowError) as exc:
        raise SandboxError(f"the listing of {path!r} holds a record it cannot read: {record!r}") from exc
