"""The tar stream a directory transfer carries, read as a tar before anything acts on it."""

from __future__ import annotations

import io
import tarfile

from tai42_contract.sandbox import SandboxError


def tar_members(tar_stream: bytes, *, verb: str) -> list[tarfile.TarInfo]:
    """The entries of ``tar_stream``, refused with :class:`~tai42_contract.sandbox.SandboxError` where it is no tar."""
    if not tar_stream:
        # An empty stream carries no entry.
        return []
    return _read_members(tar_stream, verb=verb)


def check_tar_stream(tar_stream: bytes) -> None:
    """Refuse, with :class:`~tai42_contract.sandbox.SandboxError`, a directory put's ``tar_stream`` that is no tar.

    An empty ``tar_stream`` is no tar.
    """
    _read_members(tar_stream, verb="put_file")


def _read_members(tar_stream: bytes, *, verb: str) -> list[tarfile.TarInfo]:
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
            return archive.getmembers()
    except tarfile.TarError as exc:
        raise SandboxError(f"{verb}: the directory transfer is not a tar stream: {exc}") from exc
