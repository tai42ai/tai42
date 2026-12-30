"""The tar stream a directory transfer carries, read as a tar before anything acts on it."""

from __future__ import annotations

import io
import tarfile

from tai42_contract.sandbox import SandboxNotATarStreamError, SandboxRefusedError

# The block that ends the members.
END_BLOCK = tarfile.NUL * tarfile.BLOCKSIZE

# What a global pax header may set of the members after it that changes where one lands or where the next begins,
# beside every keyword of a GNU sparse file.
_PLACING_KEYWORDS = frozenset({"path", "linkpath", "size"})


def tar_members(tar_stream: bytes) -> list[tarfile.TarInfo]:
    """The entries of ``tar_stream``, every one.

    ``tarfile.TarError`` where it is no tar, an empty stream among them, or where a header in it cannot be read. The
    members end at an end block or at the stream's own end.
    """
    return _read(tar_stream)[0]


def _read(tar_stream: bytes) -> tuple[list[tarfile.TarInfo], dict[str, str]]:
    """The entries of ``tar_stream``, as :func:`tar_members` gives them, and what its global headers set."""
    with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
        members = archive.getmembers()
        # ``getmembers`` stops with no error at a header it cannot read, past the first.
        end = archive.offset
    if tar_stream[end : end + tarfile.BLOCKSIZE] not in (b"", END_BLOCK):
        raise tarfile.ReadError(f"the header at byte {end} cannot be read")
    return members, dict(archive.pax_headers)


def directory_put_members(tar_stream: bytes) -> list[tarfile.TarInfo]:
    """The entries of a directory put's ``tar_stream``; one that is no tar is refused with the contract's class.

    A tar whose global header sets a member's name, link target or size raises :class:`SandboxRefusedError`: some
    unpackers read it, others pass over it, so the entries read here are not the ones every runtime lays.
    """
    try:
        members, shared = _read(tar_stream)
    except tarfile.TarError as exc:
        raise SandboxNotATarStreamError(str(exc)) from exc
    for keyword in shared:
        if keyword in _PLACING_KEYWORDS or keyword.startswith("GNU.sparse."):
            raise SandboxRefusedError(f"the tar's global header sets {keyword}, which not every unpack reads")
    return members
