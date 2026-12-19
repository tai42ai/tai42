"""Errors the sandbox contract raises.

One family so a consumer catches :class:`SandboxError` and reaches every
raise; the class alone tells a refusal (a :class:`SandboxRefusedError`) from a failure (any
other :class:`SandboxError`), never the text. Messages are CONSTANT-SAFE: they never interpolate a session's ``env``
values (a timeout carries partial-output LENGTHS, never content).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, cast

from tai42_contract.byte_text import byte_count_text
from tai42_contract.errors import ErrorKind
from tai42_contract.sandbox.models import SandboxSessionState


class SandboxError(Exception):
    """Base for every sandbox failure."""

    # A bare sandbox failure is an upstream (provider-side) fault.
    __tai_error_kind__ = ErrorKind.UPSTREAM_ERROR


class SandboxActsFailedError(ExceptionGroup[Exception], SandboxError):
    """Acts of one verb failed, one or several: their errors together, a failure of the verb (no refusal's kind)."""

    def derive(self, excs: Sequence[BaseException], /) -> SandboxActsFailedError:
        """A group of the same class over ``excs``, so a split or a subgroup stays a failure of the verb."""
        # The group's constructor refuses a member that is no ``Exception``.
        return SandboxActsFailedError(self.message, cast("Sequence[Exception]", excs))


class SandboxRefusedError(SandboxError):
    """An act refused before it ran: nothing made, nothing changed.

    Every other :class:`SandboxError` is a failure. A refusal with no kind of its own is raised
    as this class with its text.
    """

    __tai_error_kind__ = ErrorKind.CONFLICT


class SandboxUnavailableError(SandboxError):
    """No sandbox provider is registered.

    Raised by the facet ``require_sandbox()`` acquisition chokepoint so every
    consumer catches this ONE type when no provider backs the seam.
    """

    # No provider backs the seam — a dependency-unavailable fault.
    __tai_error_kind__ = ErrorKind.UNAVAILABLE


class SandboxSessionNotFoundError(SandboxRefusedError):
    """No live session has the requested id."""

    __tai_error_kind__ = ErrorKind.NOT_FOUND

    def __init__(self, session_id: str):
        """Build the error for the missing ``session_id``, recording it on the instance."""
        super().__init__(f"sandbox session {session_id!r} not found")
        self.session_id = session_id


class SandboxFileNotFoundError(SandboxRefusedError):
    """No file exists at the requested path in the session's workspace.

    Raised by a provider's ``get_file`` ONLY when ``path`` does not exist in the session's
    workspace. A directory read as a file is :class:`SandboxIsADirectoryError`; every OTHER read
    failure (an IO/permission/engine error, an unreadable non-file) stays the base
    :class:`SandboxError` carrying the real message, so a caller can tell a genuine miss (report the
    file absent) from a real fault (surface the error), never masking one as the other.
    """

    # The addressed file does not exist in the workspace.
    __tai_error_kind__ = ErrorKind.NOT_FOUND

    def __init__(self, path: str):
        """Build the error for the missing ``path``, recording it on the instance."""
        super().__init__(f"sandbox file {path!r} not found")
        self.path = path


class SandboxExecTimeoutError(SandboxError):
    """An ``exec`` / ``exec_start`` exceeded its ``timeout_seconds``.

    Carries the partial-output LENGTHS (never the content — output may hold
    secrets read from ``env``) so a caller can log the shape of what was produced
    before the kill. When the exec's output ended with the kill, they count every
    byte the exec produced; when a process the command started still held the
    output after the kill, they count the output received up to the stop, and a
    note on the error says so.
    """

    # An exec exceeded its timeout budget.
    __tai_error_kind__ = ErrorKind.TIMED_OUT

    def __init__(self, *, timeout_seconds: float, stdout_len: int, stderr_len: int):
        """Build the timeout error from the budget and the partial-output byte lengths."""
        super().__init__(
            f"sandbox exec exceeded its {timeout_seconds}s timeout "
            f"(stdout {byte_count_text(stdout_len)}, stderr {byte_count_text(stderr_len)})"
        )
        self.timeout_seconds = timeout_seconds
        self.stdout_len = stdout_len
        self.stderr_len = stderr_len


class SandboxSpecRejectedError(SandboxRefusedError):
    """A :class:`~tai42_contract.sandbox.SandboxSessionSpec` cannot be honored.

    ONE error for two causes the message distinguishes: EITHER the provider
    cannot enforce the spec (e.g. ``persistent`` on a provider without durable
    storage, an unenforceable cap) OR the spec violates the operator policy at the
    kit session-create chokepoint (a ``network`` looser than the egress ceiling,
    an ``isolation`` below the floor, ``persistent`` while durable is off). The
    message names which; the family never silently downgrades a rejected spec.
    """

    # The submitted session spec cannot be honored — a rejected input.
    __tai_error_kind__ = ErrorKind.BAD_INPUT


class SandboxDurabilityChangeError(SandboxSpecRejectedError):
    """An ephemeral spec over a workspace key whose durable disks stand: a session asleep on them, or disks kept."""

    def __init__(self, workspace_key: str):
        """Build the refusal over the durable disks of ``workspace_key``."""
        super().__init__(f"workspace {workspace_key} has durable disks: a wake cannot change durability")
        self.workspace_key = workspace_key


class SandboxEnvironmentNotReadyError(SandboxRefusedError):
    """A create naming a prepared environment that is not ready: never prepared, removed or still being prepared."""

    def __init__(self, cache_key: str):
        """Build the refusal for the environment of ``cache_key``."""
        super().__init__(f"prepared environment {cache_key} is not ready")
        self.cache_key = cache_key


class SandboxCreateTakenOverError(SandboxError):
    """A create whose claim another worker took before its session was running: a failure, the disks kept."""

    def __init__(self, workspace_key: str):
        """Build the failure of the create over ``workspace_key``."""
        super().__init__(f"the create of workspace {workspace_key} was taken over by another worker")
        self.workspace_key = workspace_key


class SandboxVerbNotSupportedError(SandboxRefusedError):
    """The provider does not offer the verb: ``<verb>: not supported by <provider>``.

    A verb of the contract a provider lacks answers with this refusal, never a silent no-op.
    """

    __tai_error_kind__ = ErrorKind.UNAVAILABLE

    def __init__(self, verb: str, provider: str):
        """Build the refusal of ``verb`` by the provider class named ``provider``."""
        super().__init__(f"{verb}: not supported by {provider}")
        self.verb = verb
        self.provider = provider


class SandboxWorkspaceHeldError(SandboxRefusedError):
    """A create over a workspace key whose session is ``creating`` or ``running``."""

    def __init__(self, workspace_key: str):
        """Build the refusal over the session up on ``workspace_key``."""
        super().__init__(f"a session is up on workspace {workspace_key}")
        self.workspace_key = workspace_key


class SandboxWorkspaceHeldBySessionError(SandboxRefusedError):
    """A removal of a workspace whose key a ledger row holds, whatever the row's state."""

    def __init__(self, workspace_key: str, session_id: str):
        """Build the refusal over ``workspace_key``, held by the row of ``session_id``."""
        super().__init__(f"workspace {workspace_key} is held by session {session_id}")
        self.workspace_key = workspace_key
        self.session_id = session_id


class SandboxSessionBeingCreatedError(SandboxRefusedError):
    """A sleep or a destroy of a session whose create is still under way."""

    def __init__(self, workspace_key: str):
        """Build the refusal over the create under way on ``workspace_key``."""
        super().__init__(f"a session is being created on workspace {workspace_key}")
        self.workspace_key = workspace_key


class SandboxEphemeralSleepError(SandboxRefusedError):
    """A sleep of an ephemeral session, which has no disk that outlives its compute."""

    def __init__(self, session_id: str):
        """Build the refusal for ``session_id``."""
        super().__init__("an ephemeral session cannot sleep: its one disk dies with its compute")
        self.session_id = session_id


class SandboxSessionNotRunningError(SandboxRefusedError):
    """An exec or a files verb on a session whose compute is not up: its row is ``creating`` or ``asleep``."""

    def __init__(self, session_id: str, state: SandboxSessionState):
        """Build the refusal for ``session_id``, its row in ``state``."""
        super().__init__(f"session {session_id} is {state}: its compute is not up")
        self.session_id = session_id
        self.state = state


class SandboxSessionHasNoTtlError(SandboxRefusedError):
    """A ``touch`` on a session whose ``ttl_seconds`` is ``null``: there is no TTL to refresh."""

    def __init__(self, session_id: str):
        """Build the refusal for ``session_id``."""
        super().__init__("this session has no TTL")
        self.session_id = session_id


class SandboxPathOutsideWorkspaceError(SandboxRefusedError):
    """A files verb's ``path`` resolves outside the workspace root."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT

    def __init__(self, path: str, root: str):
        """Build the refusal of ``path`` against the workspace ``root``."""
        super().__init__(f"path {path} leaves the workspace")
        self.path = path
        self.root = root


class SandboxTarMemberOutsideWorkspaceError(SandboxRefusedError):
    """A directory ``put_file`` with a tar member that lands outside the workspace or is named by an absolute path.

    Refused before anything of the tar is unpacked.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT

    def __init__(self, member: str):
        """Build the refusal of the tar member named ``member``."""
        super().__init__(f"tar member {member} leaves the workspace")
        self.member = member


class SandboxIsADirectoryError(SandboxRefusedError):
    """A file verb at a workspace ``path`` that is a directory: a get or a put without ``directory``."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT

    def __init__(self, path: str):
        """Build the refusal of ``path``."""
        super().__init__(f"path {path!r} is a directory")
        self.path = path


class SandboxNotADirectoryError(SandboxRefusedError):
    """A listing, or a directory's get or put, at a workspace ``path`` that is something else than a directory."""

    def __init__(self, path: str):
        """Build the refusal of ``path``."""
        super().__init__(f"path {path!r} is not a directory")
        self.path = path


class SandboxPlatformPathError(SandboxRefusedError):
    """A files verb's ``path`` is the platform's marker file, which no files verb serves or writes."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT

    def __init__(self, path: str):
        """Build the refusal of ``path``."""
        super().__init__(f"path {path} is the platform's")
        self.path = path


class SandboxPutFileBoundError(SandboxRefusedError):
    """A ``put_file`` past the put-file bound, refused before the transfer starts."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT

    def __init__(self, size: int, limit: int):
        """Build the refusal of a ``size``-byte put against the ``limit``-byte bound."""
        super().__init__(f"a put of {size} bytes passes the bound {limit}")
        self.size = size
        self.limit = limit


class SandboxNotATarStreamError(SandboxRefusedError):
    """A directory ``put_file`` whose ``data`` is no tar stream, refused before anything is unpacked."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT

    def __init__(self, reason: str):
        """Build the refusal naming the ``reason`` the stream could not be read as a tar."""
        super().__init__(f"the directory transfer is not a tar stream: {reason}")
        self.reason = reason


class SandboxDiskLostError(SandboxRefusedError):
    """A create over kept disks where a marker is missing or names another id: the disk is not the session's own.

    ``disk`` is ``workspace`` or ``home``; ``marker_id`` the id the marker carries, ``None`` where
    there is no marker.
    """

    def __init__(self, disk: Literal["workspace", "home"], marker_id: str | None):
        """Build the refusal naming the lost ``disk`` and what its marker read."""
        found = "no marker" if marker_id is None else f"marker of {marker_id}"
        super().__init__(f"{disk} lost: {found}")
        self.disk = disk
        self.marker_id = marker_id
