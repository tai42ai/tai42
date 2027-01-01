"""``ManagedSandboxSession`` — a provider's runtime session, its I/O carrier and nothing else.

A provider subclasses this, declares where an exec finds its workspace, its home and its private directory, and
implements the primitives ``_stat``, ``_exec``, ``_exec_start``, ``_put_file`` and ``_get_file``; ``_list_dir`` and
the directory transfers answer the loud refusal of a verb the provider lacks until it implements them, and
``check_verb`` gives that refusal before any path of the verb is read. The session's identity and lifecycle — the
ledger id, ``info``, ``touch``, ``destroy`` —, its environment, and the bounds, the path resolution and the
containment of every verb are the kit session's, which builds the runtime
session and delegates each runtime act to it; no consumer receives a runtime session. Every path a files primitive
receives is absolute and resolved by the kit, every symbolic link on it followed.
"""

from __future__ import annotations

import tarfile
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal

from tai42_contract.sandbox import (
    ExecResult,
    SandboxDirEntry,
    SandboxExecHandle,
    SandboxVerbNotSupportedError,
)

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


PathEntryKind = Literal["file", "directory", "symlink", "other"]


@dataclass(frozen=True, slots=True)
class PathEntry:
    """What is at one path, the path's own last component read and not followed.

    ``kind`` is the entry's kind. ``link_target`` is, for a symbolic link, the link's own target path, relative to
    the link's directory or absolute, one hop; ``None`` on any other kind.
    """

    kind: PathEntryKind
    link_target: str | None


class ManagedSandboxSession(ABC):
    """The runtime session base every provider session extends.

    ``id`` is the provider's own object id; it names no ledger row and is never a ledger key.
    """

    # Each optional primitive, to the contract verb its refusal names.
    _OPTIONAL_VERBS: ClassVar[Mapping[str, str]] = {
        "_list_dir": "list_dir",
        "_get_directory": "get_file(directory=True)",
        "_put_directory": "put_file(directory=True)",
    }

    def __init__(self, *, sandbox: ManagedSandbox, session_id: str) -> None:
        """Bind the runtime session to its owning ``sandbox`` and the provider's ``session_id``."""
        self._sandbox = sandbox
        self._session_id = session_id

    @property
    def id(self) -> str:
        """The provider's own id of this runtime session's object."""
        return self._session_id

    def check_verb(self, primitive: str) -> None:
        """Raise the base's refusal of the verb of ``primitive``, an optional one, where this runtime lacks it."""
        if getattr(type(self), primitive) is getattr(ManagedSandboxSession, primitive):
            raise self._verb_not_supported(primitive)

    def _verb_not_supported(self, primitive: str) -> SandboxVerbNotSupportedError:
        """The refusal of the verb of the optional ``primitive``."""
        return SandboxVerbNotSupportedError(self._OPTIONAL_VERBS[primitive], type(self._sandbox).__name__)

    @property
    @abstractmethod
    def workspace_path(self) -> str:
        """The ABSOLUTE root path of this session's workspace, with no symbolic link on it."""

    @property
    @abstractmethod
    def home_path(self) -> str:
        """The ABSOLUTE path of this session's home, as an exec in it sees it."""

    @property
    @abstractmethod
    def private_dir_path(self) -> str:
        """The ABSOLUTE path, as an exec sees it, of a writable directory of this compute alone, which dies with it.

        It is never the temp folder a session's commands use and may empty: the platform's own files stand in it.
        """

    @abstractmethod
    async def _stat(self, path: str) -> PathEntry | None:
        """The entry at the absolute runtime ``path``, or ``None`` where nothing is there.

        ``path`` is ``<directory>/<name>`` where the kit has just read ``<directory>`` as a directory (the workspace
        root is one). A runtime failure (an engine error, a host error that is no "no such entry") raises
        :class:`~tai42_contract.sandbox.SandboxError`; the runtime never answers ``None`` for a failure.
        """

    @abstractmethod
    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        """Run ``argv`` as given to completion in the absolute directory ``cwd``, under the compute's own environment.

        On ``timeout_seconds``' expiry the exec is killed and :class:`~tai42_contract.sandbox.SandboxExecTimeoutError`
        raised. ``stdin`` is written, then ended, where it is not ``None``. Output past ``max_output_bytes`` ends the
        exec; the result then carries ``output_truncated`` with the bytes dropped.
        """

    @abstractmethod
    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        """Start ``argv`` as given, interactively, in the absolute directory ``cwd``, its stdin open.

        It runs under the compute's own environment. On ``timeout_seconds``' expiry the exec is killed and the
        returned handle's ``output`` iterator raises :class:`~tai42_contract.sandbox.SandboxExecTimeoutError`;
        ``None`` is no deadline, the exec then running to its own end, a kill or the compute's end.
        """

    @abstractmethod
    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        """Write ``data`` to the regular file at ``path``, making the directories between it and ``existing_directory``.

        ``path`` is the resolved path, no link on it; ``existing_directory`` the deepest directory on it that exists.
        """

    @abstractmethod
    async def _get_file(self, path: str) -> bytes:
        """Read the resolved ``path``, which the kit read as a regular file.

        Where the workspace changed since: raise :class:`~tai42_contract.sandbox.SandboxFileNotFoundError` when
        nothing is there now, :class:`~tai42_contract.sandbox.SandboxIsADirectoryError` when a directory is, and the
        base :class:`~tai42_contract.sandbox.SandboxError` for any other kind.
        """

    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:  # noqa: ARG002 - what an overrider unpacks and where; the default refuses every put
        """Unpack ``tar_stream`` as it is into the resolved directory ``path``.

        Refused until the provider implements it. ``path`` is an existing directory or one to be made with the
        directories between it and ``existing_directory``, the deepest directory on it that exists (``path`` itself
        where it does). ``tar_stream`` is a tar stream whose every member the kit has judged where it lands: a
        directory, a regular file, a symbolic link or a fifo, inside the workspace and not at the platform's marker.
        Each lands with its own mode, a symbolic link with its target as given; a member that is no directory takes
        the place of the file, link or fifo standing at its name, a link there not followed.
        """
        raise self._verb_not_supported("_put_directory")

    async def _finish_directory_put(self, path: str, landed: Mapping[str, tarfile.TarInfo]) -> None:  # noqa: ARG002 - what an overrider's put left undone; the default's put leaves nothing
        """Do what :meth:`_put_directory` left undone of the tar it unpacked into the resolved directory ``path``.

        Called once it returned; nothing is left undone unless a provider says so here. ``landed`` holds the last
        member landing at each path, by that path: absolute, as the kit judged it, no symbolic link above its last
        component. A member's own name may lead elsewhere once the whole tar is unpacked.
        """
        return

    async def _get_directory(self, path: str) -> bytes:  # noqa: ARG002 - the directory an overrider reads; the default refuses every read
        """The resolved directory ``path`` as the tar stream ``tar -c -C <path> .`` writes, every entry.

        Refused until the provider implements it.
        """
        raise self._verb_not_supported("_get_directory")

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:  # noqa: ARG002 - the directory an overrider lists; the default refuses every listing
        """Every entry of the resolved directory ``path``; refused until the provider implements it."""
        raise self._verb_not_supported("_list_dir")
