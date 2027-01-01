"""Local files, and a local folder's files, as the parts of an upload, each opened when its bytes are sent.

An upload of any number and size of files holds one open file and one chunk of it.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import IO, NoReturn, cast

import typer

from tai42_cli.commands._common import unreadable_path

#: A file as an upload carries it: its path there, and its content.
UploadFile = tuple[str, IO[bytes]]


class _OpenedWhenRead:
    """The file at ``path``, opened at its first read and closed at its end."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._file: IO[bytes] | None = None

    def read(self, size: int, /) -> bytes:
        if self._file is None:
            self._file = self._path.open("rb")
        chunk = self._file.read(size)
        if not chunk:
            self._file.close()
        return chunk


def _upload_file(name: str, path: Path) -> UploadFile:
    # The form encoder asks of a file its ``read`` alone.
    return name, cast(IO[bytes], _OpenedWhenRead(path))


def named_files(paths: Sequence[Path]) -> list[UploadFile]:
    """Each of the local files ``paths``, at its own name."""
    return [_upload_file(path.name, path) for path in paths]


def folder_files(folder: Path, *, param_hint: str) -> list[UploadFile]:
    """Every file below ``folder``, at its path below it, in the order of the paths.

    A linked folder is read as a folder. A folder that cannot be listed, and one that holds no file, raise a usage
    error naming the option.
    """

    def refuse(exc: OSError) -> NoReturn:
        raise unreadable_path(folder, exc, param_hint=param_hint) from exc

    walked = folder.walk(on_error=refuse, follow_symlinks=True)
    paths = sorted(parent / name for parent, _folders, names in walked for name in names)
    if not paths:
        raise typer.BadParameter(f"{str(folder)!r} holds no file: upload at least one file", param_hint=param_hint)
    return [_upload_file(path.relative_to(folder).as_posix(), path) for path in paths]


__all__ = ["UploadFile", "folder_files", "named_files"]
