"""The tar stream a directory transfer carries, read as a tar before anything acts on it."""

from __future__ import annotations

import io
import tarfile

from tai42_contract.sandbox import SandboxNotATarStreamError


def tar_members(tar_stream: bytes) -> list[tarfile.TarInfo]:
    """The entries of ``tar_stream``; ``tarfile.TarError`` where it is no tar, an empty stream among them."""
    with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
        return archive.getmembers()


def check_tar_stream(tar_stream: bytes) -> None:
    """Refuse a directory put's ``tar_stream`` that is no tar with the contract's class, before anything acts on it."""
    try:
        tar_members(tar_stream)
    except tarfile.TarError as exc:
        raise SandboxNotATarStreamError(str(exc)) from exc
