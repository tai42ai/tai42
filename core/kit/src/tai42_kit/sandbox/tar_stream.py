"""The tar stream a directory transfer carries, read as a tar before anything acts on it."""

from __future__ import annotations

import io
import tarfile

from tai42_contract.sandbox import SandboxNotATarStreamError

# The block that ends the members.
END_BLOCK = tarfile.NUL * tarfile.BLOCKSIZE


def tar_members(tar_stream: bytes) -> list[tarfile.TarInfo]:
    """The entries of ``tar_stream``, every one.

    ``tarfile.TarError`` where it is no tar, an empty stream among them, or where a header in it cannot be read. The
    members end at an end block or at the stream's own end.
    """
    with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
        members = archive.getmembers()
        # ``getmembers`` stops with no error at a header it cannot read, past the first.
        end = archive.offset
    if tar_stream[end : end + tarfile.BLOCKSIZE] not in (b"", END_BLOCK):
        raise tarfile.ReadError(f"the header at byte {end} cannot be read")
    return members


def directory_put_members(tar_stream: bytes) -> list[tarfile.TarInfo]:
    """The entries of a directory put's ``tar_stream``; one that is no tar is refused with the contract's class."""
    try:
        return tar_members(tar_stream)
    except tarfile.TarError as exc:
        raise SandboxNotATarStreamError(str(exc)) from exc
