"""``ManagedSandboxSession`` — a provider's runtime session, its I/O carrier and nothing else.

A provider subclasses this and implements its runtime I/O (``workspace_path``, ``exec``,
``exec_start``, ``put_file``, ``get_file``); ``list_dir`` and the directory transfers answer the
loud refusal of a verb the provider lacks until it implements them. The session's identity and
lifecycle — the ledger id, ``info``, ``touch``, ``destroy`` — and the bounds and containment of
every verb are the kit session's (:mod:`~tai42_kit.sandbox.kit_session`), which holds the runtime
session and delegates each runtime act to it; no consumer receives a runtime session.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING

from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult, SandboxDirEntry, SandboxExecHandle, SandboxVerbNotSupportedError

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


class ManagedSandboxSession(ABC):
    """The runtime session base every provider session extends.

    ``id`` is the provider's own object id; it names no ledger row and is never a ledger key.
    """

    def __init__(self, *, sandbox: ManagedSandbox, session_id: str) -> None:
        """Bind the runtime session to its owning ``sandbox`` and the provider's ``session_id``."""
        self._sandbox = sandbox
        self._session_id = session_id

    @property
    def id(self) -> str:
        """The provider's own id of this runtime session's object."""
        return self._session_id

    @property
    @abstractmethod
    def workspace_path(self) -> str:
        """The ABSOLUTE root path of this session's workspace."""

    @abstractmethod
    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        """Run ``argv`` to completion, as :meth:`~tai42_contract.sandbox.SessionSandbox.exec` states.

        Output past ``output_max_bytes`` ends the exec; the result then carries ``output_truncated``
        with the bytes dropped.
        """

    @abstractmethod
    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        """Start ``argv`` interactively, as :meth:`~tai42_contract.sandbox.SessionSandbox.exec_start` states."""

    @abstractmethod
    async def put_file(self, path: str, data: bytes) -> None:
        """Write ``data`` to ``path``, an absolute path inside the workspace."""

    @abstractmethod
    async def get_file(self, path: str) -> bytes:
        """Read ``path``, an absolute path inside the workspace.

        Raise :class:`~tai42_contract.sandbox.SandboxFileNotFoundError` when ``path`` does not exist,
        and :class:`~tai42_contract.sandbox.SandboxIsADirectoryError` when it is a directory.
        """

    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        """Unpack ``tar_stream`` into the directory ``path``; refused until the provider implements it.

        ``path`` resolved as the runtime resolves it, every link followed and contained. An entry whose write
        would land at the platform's marker — through a link the workspace holds or one an earlier entry of
        the same tar made, or as a hard link to it — raises
        :class:`~tai42_contract.sandbox.SandboxPlatformPathError` and the marker's bytes stay as they were;
        where the workspace as it stands routes an entry there, nothing of the tar lands. A stream that is no
        tar raises :class:`~tai42_contract.sandbox.SandboxError` and nothing of it lands.
        """
        raise SandboxVerbNotSupportedError("put_file(directory=True)", type(self._sandbox).__name__)

    async def get_directory(self, path: str) -> bytes:
        """The directory ``path`` as a tar stream; refused until the provider implements it.

        ``path`` resolved as the runtime resolves it, every link followed and contained; the tar carries no
        platform's marker (:func:`~tai42_kit.sandbox.session_marker.without_marker` on the resolved path).
        """
        raise SandboxVerbNotSupportedError("get_file(directory=True)", type(self._sandbox).__name__)

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        """The entries of the directory ``path``; refused until the provider implements it.

        ``path`` resolved as the runtime resolves it, every link followed and contained; the platform's marker is
        never among them (:func:`~tai42_kit.sandbox.session_marker.entries_without_marker` on the resolved path).
        """
        raise SandboxVerbNotSupportedError("list_dir", type(self._sandbox).__name__)
