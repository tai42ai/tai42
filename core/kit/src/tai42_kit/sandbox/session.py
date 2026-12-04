"""``ManagedSandboxSession`` — a provider's runtime session, its I/O carrier and nothing else.

A provider subclasses this and implements its runtime I/O (``workspace_path``, ``stat_path``, ``exec``,
``exec_start``, ``put_file``, ``get_file``); ``list_dir`` and the directory transfers answer the
loud refusal of a verb the provider lacks until it implements them, and ``check_verb`` gives that
refusal before any path of the verb is read. The session's identity and
lifecycle — the ledger id, ``info``, ``touch``, ``destroy`` — and the bounds, the path resolution and
the containment of every verb are the kit session's (:mod:`~tai42_kit.sandbox.kit_session`), which
holds the runtime session and delegates each runtime act to it; no consumer receives a runtime
session. Every path and ``cwd`` a runtime verb receives is absolute and resolved by the kit, every
symbolic link on it followed.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, ClassVar

from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxDirEntry,
    SandboxDirEntryKind,
    SandboxExecHandle,
    SandboxVerbNotSupportedError,
)

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


class UnfollowableLink(Enum):
    """Why a runtime whose filesystem followed a symbolic link for it found no path at its end."""

    # A non-directory lies on the way: nothing is or can be at or under the link.
    CROSSES_NON_DIRECTORY = auto()
    # The links never end.
    TOO_MANY_LINKS = auto()


@dataclass(frozen=True, slots=True)
class PathEntry:
    """What is at one path, the path's own last component read and not followed.

    ``kind`` is the entry's kind. ``link_target`` is, for a symbolic link, where it points as the runtime reads it:
    the link's own target path, relative to the link's directory or absolute; a runtime that can read only the path
    its filesystem evaluates the link to answers that path, or, where that evaluation found none, why
    (:class:`UnfollowableLink`). ``None`` on any other kind.
    """

    kind: SandboxDirEntryKind
    link_target: str | UnfollowableLink | None


class ManagedSandboxSession(ABC):
    """The runtime session base every provider session extends.

    ``id`` is the provider's own object id; it names no ledger row and is never a ledger key.
    """

    # Each optional verb's runtime method, to the contract verb its refusal names.
    _OPTIONAL_VERBS: ClassVar[Mapping[str, str]] = {
        "list_dir": "list_dir",
        "get_directory": "get_file(directory=True)",
        "put_directory": "put_file(directory=True)",
    }

    def __init__(self, *, sandbox: ManagedSandbox, session_id: str) -> None:
        """Bind the runtime session to its owning ``sandbox`` and the provider's ``session_id``."""
        self._sandbox = sandbox
        self._session_id = session_id

    @property
    def id(self) -> str:
        """The provider's own id of this runtime session's object."""
        return self._session_id

    def check_verb(self, method_name: str) -> None:
        """Raise the base's refusal of the optional verb ``method_name`` where this runtime does not implement it."""
        if getattr(type(self), method_name) is getattr(ManagedSandboxSession, method_name):
            raise self._verb_not_supported(method_name)

    def _verb_not_supported(self, method_name: str) -> SandboxVerbNotSupportedError:
        """The refusal of the optional verb whose runtime method is ``method_name``."""
        return SandboxVerbNotSupportedError(self._OPTIONAL_VERBS[method_name], type(self._sandbox).__name__)

    @property
    @abstractmethod
    def workspace_path(self) -> str:
        """The ABSOLUTE root path of this session's workspace."""

    @abstractmethod
    async def stat_path(self, path: str) -> PathEntry | None:
        """The entry at the absolute runtime ``path``, or ``None`` where nothing is there.

        ``path`` is ``<directory>/<name>`` where the kit has just read ``<directory>`` as a directory (the workspace
        root is one). A runtime failure (an engine error, a host error that is no "no such entry") raises
        :class:`~tai42_contract.sandbox.SandboxError`; the runtime never answers ``None`` for a failure.
        """

    @abstractmethod
    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        """Run ``argv`` to completion in the absolute directory ``cwd``.

        As :meth:`~tai42_contract.sandbox.SessionSandbox.exec` states. Output past ``output_max_bytes`` ends the
        exec; the result then carries ``output_truncated`` with the bytes dropped.
        """

    @abstractmethod
    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        """Start ``argv`` interactively in the absolute directory ``cwd``.

        As :meth:`~tai42_contract.sandbox.SessionSandbox.exec_start` states.
        """

    @abstractmethod
    async def put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        """Write ``data`` to the regular file at ``path``, making the directories between it and ``existing_directory``.

        ``path`` is the resolved path, no link on it; ``existing_directory`` the deepest directory on it that exists.
        """

    @abstractmethod
    async def get_file(self, path: str) -> bytes:
        """Read the resolved ``path``, which the kit read as a regular file.

        Where the workspace changed since: raise :class:`~tai42_contract.sandbox.SandboxFileNotFoundError` when
        nothing is there now, :class:`~tai42_contract.sandbox.SandboxIsADirectoryError` when a directory is, and the
        base :class:`~tai42_contract.sandbox.SandboxError` for any other kind.
        """

    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        """Unpack ``tar_stream`` into the resolved directory ``path``; refused until the provider implements it.

        ``path`` is an existing directory or one to be made. An entry whose write would land at the platform's
        marker — through a link the workspace holds or one an earlier entry of the same tar made, or as a hard link
        to it — raises :class:`~tai42_contract.sandbox.SandboxPlatformPathError` and the marker's bytes stay as they
        were; where the workspace as it stands routes an entry there, nothing of the tar lands. ``tar_stream`` is a
        tar stream: the kit session refuses one that is not before this runs.
        """
        raise self._verb_not_supported("put_directory")

    async def get_directory(self, path: str) -> bytes:
        """The resolved directory ``path`` as a tar stream, every entry; refused until the provider implements it."""
        raise self._verb_not_supported("get_directory")

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        """Every entry of the resolved directory ``path``; refused until the provider implements it."""
        raise self._verb_not_supported("list_dir")
