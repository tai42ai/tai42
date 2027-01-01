"""The sandbox ABCs — the provider face, one session, its narrowed handle, and one interactive exec.

The app core depends only on these interfaces and stays sandbox-agnostic;
concrete providers implement them (the kit ships a :class:`Sandbox` base carrying the
durable ledger, the claims and the session handle, so a provider writes only its runtime
I/O) and register via ``@tai42_app.sandboxes.register_sandbox``. The contract carries no logic.

PATH CONTRACT: the ``path`` of ``put_file`` / ``get_file`` / ``list_dir`` is
WORKSPACE-RELATIVE and CONTAINED on every provider: a value resolving outside the
workspace — an absolute one included — is refused, and the home disk is never served.
A path resolves component by component, every symbolic link on it followed by the path it
names and contained in the workspace; each verb acts on the resolved path.
The ``cwd`` of ``exec`` / ``exec_start`` is WORKSPACE-RELATIVE by default (resolved
against ``workspace_path`` with containment; unset defaults to ``workspace_path``); an
absolute ``cwd`` is the caller's own responsibility.

FAILURE CONTRACT: every error a verb raises is a :class:`SandboxError`. An exception of any other
class a verb meets, the provider's runtime's or the ledger store's, is raised as a bare
:class:`SandboxError`, a failure, with that exception as its ``__cause__``. A cancellation is
raised as it is.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence

from pydantic import SecretStr

from tai42_contract.needed_settings import NeedsSettings
from tai42_contract.sandbox.capabilities import ProviderCapabilities
from tai42_contract.sandbox.models import (
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentRef,
    SandboxDirEntry,
    SandboxSessionInfo,
    SandboxSessionSpec,
    SandboxStreamChunk,
    SandboxStreamExit,
)
from tai42_contract.sandbox.policy import SandboxPolicy


class SandboxExecHandle(ABC):
    """A live interactive exec started by :meth:`SandboxSession.exec_start`.

    CONCURRENCY CONTRACT: :meth:`write_stdin` / :meth:`close_stdin` MUST be safe
    to call concurrently with active :attr:`output` iteration — a provider that
    serializes reads and writes on one attach stream does its OWN demux/buffering
    (a deadlocking handle is non-conformant). A single :meth:`write_stdin` call
    delivers its bytes intact and in order (the provider must not split or reorder
    them); a consumer multiplexing a line protocol holds its OWN single-writer
    lock so each message is one atomic call — the provider does no framing.

    LIFETIME CONTRACT: :meth:`kill` may be called at any time and more than once.
    Once the exec has exited it is idempotent and never raises, and the exit status
    :attr:`output` reports stays the exec's own; :meth:`write_stdin` then raises a
    typed :class:`SandboxError` (never an arbitrary exception). A handle may keep
    provider resources until :meth:`kill` has returned or its session is destroyed,
    and the exec's own exit releases none of them: a consumer done with a handle
    calls :meth:`kill`.
    """

    @abstractmethod
    async def write_stdin(self, data: bytes) -> None:
        """Deliver ``data`` to the exec's stdin intact and in order."""

    @abstractmethod
    async def close_stdin(self) -> None:
        """Signal end-of-input to the exec."""

    @property
    @abstractmethod
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        """The interleaved stdout/stderr stream, terminated by one :class:`SandboxStreamExit`.

        On ``timeout_seconds`` expiry the provider kills the exec and the iterator raises
        :class:`SandboxExecTimeoutError`; an exec started with ``None`` has no expiry. A provider
        that reports a failure of the exec itself, such as stdin input it accepted that the exec
        never got, ends the stream with a :class:`SandboxError` instead of the exit item. Once
        :meth:`kill` has returned, the stream ends as that method states, after the output the
        provider received before the kill, which it still yields, in order.
        """

    @abstractmethod
    async def kill(self) -> None:
        """Terminate the exec. Idempotent, never raising once the exec has exited, and callable at any time.

        Once this returns, :attr:`output` ends promptly and raises no timeout, even past the
        deadline. The output the provider received before the kill, read or not, is still
        yielded, in order: every whole unit of output (a chunk, a frame, a message) its own
        process had already taken in from the exec's transport, its buffered and queued output
        included. Output not yet taken in at the kill, still on its way or held by the operating
        system or the exec's runtime, and the part of a unit still arriving, may end with the
        exec. The stream then ends with exactly one :class:`SandboxStreamExit` carrying the
        exec's exit status, or with a :class:`SandboxError` when the provider cannot read that
        status, which it never invents. A failure of the exec itself that the provider reported
        before the kill, as :attr:`output` describes, still ends the stream with that
        :class:`SandboxError`: the kill never clears it. Whether a kill also stops processes the
        command started and left running, before or after the command's own exit, is the
        provider's behaviour, stated in its documentation; the contract promises the exec's own
        end only.
        """


class SessionSandbox(ABC):
    """The narrowed handle a kind receives: it runs code and moves files, and nothing else.

    Every exec and every files verb on a session that is not ``running`` is refused with
    :class:`SandboxSessionNotRunningError`.

    It carries none of the session's lifecycle (``touch``, ``destroy``, ``info``, ``id``):
    those are the platform's acts.
    """

    @property
    @abstractmethod
    def workspace_path(self) -> str:
        """The provider's ABSOLUTE root path for THIS session's workspace.

        Also carried on :class:`SandboxSessionInfo`. Anchors the workspace-relative
        resolution of ``cwd`` / ``path`` (see the module path contract).
        """

    @property
    @abstractmethod
    def policy(self) -> SandboxPolicy:
        """The policy the session runs under, read-only: the one place a consumer reads its flags."""

    @abstractmethod
    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
    ) -> ExecResult:
        """Run ``argv`` to completion and return its :class:`ExecResult`.

        ``timeout_seconds`` is REQUIRED: on expiry the exec is killed and
        :class:`SandboxExecTimeoutError` raised. ``env`` overlays the session's
        base ``spec.env`` (per-exec keys override on collision); ``env`` and ``stdin`` are
        credential channels. ``cwd`` follows the module path contract. Output past the exec
        output bound ends the exec and the result carries ``output_truncated``.
        """

    @abstractmethod
    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float | None,
    ) -> SandboxExecHandle:
        """Start ``argv`` as an INTERACTIVE exec, returning a :class:`SandboxExecHandle`.

        ``timeout_seconds`` is REQUIRED: on expiry the exec is killed and the handle's
        ``output`` iterator raises :class:`SandboxExecTimeoutError`; output past the exec
        output bound kills the exec and its exit item carries ``output_truncated``. ``None``
        starts an exec with no deadline, whose output is under no bound: it runs until it
        exits, :meth:`SandboxExecHandle.kill` ends it or its session's compute ends, and it
        does not keep its session from being reaped. ``env`` and ``cwd`` follow the same rules
        as :meth:`exec`.
        """

    @abstractmethod
    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        """Write ``data`` to the workspace ``path``; with ``directory``, ``data`` is a tar stream unpacked there.

        Refused before the transfer starts: past the put-file bound with
        :class:`SandboxPutFileBoundError`, a path outside the workspace with
        :class:`SandboxPathOutsideWorkspaceError`, and a path at the platform's marker — alone or
        as a tar member — with :class:`SandboxPlatformPathError`. A put at a directory is refused with
        :class:`SandboxIsADirectoryError`; a path under a file, or at something that is not a regular
        file, with :class:`SandboxRefusedError`. A put at a symbolic link writes what it resolves to.

        With ``directory``, a path at something that is not a directory is refused with
        :class:`SandboxNotADirectoryError`, ``data`` that is no tar stream with
        :class:`SandboxNotATarStreamError`, a member that lands outside the workspace or is named by
        an absolute path with :class:`SandboxTarMemberOutsideWorkspaceError`, and one under a file, or
        that is no directory, regular file, symbolic link or fifo, with :class:`SandboxRefusedError`, each
        before anything is unpacked; so is a tar whose global header sets a member's name, link target or
        size. A hard-link member whose target names a regular file, symbolic link or fifo among the
        members before it lands as a copy of that member under its own name, two entries sharing
        nothing, and the put-file bound counts the copy; any other hard link is refused with
        :class:`SandboxRefusedError` before anything is unpacked. A symbolic-link member
        is written with its target as given; one whose own name ends in ``.`` or ``..``, and one named
        where a directory stands, is refused with :class:`SandboxRefusedError` before anything is
        unpacked.
        """

    @abstractmethod
    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        """Read the workspace ``path``; with ``directory``, the directory as a tar stream.

        Raise :class:`~tai42_contract.sandbox.SandboxFileNotFoundError` when ``path`` does not
        exist, and :class:`~tai42_contract.sandbox.SandboxIsADirectoryError` when, without
        ``directory``, ``path`` is a directory; any other read failure raises the base
        :class:`SandboxError` with the real message. A ``path`` at something that is not a regular
        file is refused with :class:`SandboxRefusedError`; with ``directory``, one at something that is
        not a directory with :class:`SandboxNotADirectoryError`.
        A symbolic link at or on ``path`` is read as what it resolves to. The containment and marker
        refusals are :meth:`put_file`'s; a directory's tar never carries the marker.
        """

    @abstractmethod
    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        """The entries of the workspace directory ``path``, the platform's marker never among them.

        Raise :class:`SandboxFileNotFoundError` when ``path`` does not exist, and
        :class:`SandboxNotADirectoryError` when it is not a directory.
        """


class SandboxSession(SessionSandbox):
    """One sandbox session: its handle plus its identity and lifecycle."""

    @property
    @abstractmethod
    def id(self) -> str:
        """This session's ledger id, minted by the platform."""

    @abstractmethod
    async def info(self) -> SandboxSessionInfo:
        """This session's observable state, read from its ledger row."""

    @abstractmethod
    async def touch(self) -> None:
        """Refresh ``expires_at`` by the session's ttl — a keep-alive turn; a later one stands.

        Refused with :class:`SandboxSessionHasNoTtlError` on a session with no TTL and with
        :class:`SandboxSessionNotFoundError` on a session whose row is gone, which the call never
        writes back.
        """

    @abstractmethod
    async def destroy(self, *, remove_workspace: bool = True) -> None:
        """End this session: :meth:`Sandbox.destroy_session` on its id."""


class Sandbox(NeedsSettings, ABC):
    """Abstract sandbox provider for a Tai app.

    A provider creates, sleeps, wakes and destroys :class:`SandboxSession` instances over
    durable workspace disks, prepares environments once, and reaps expired sessions. The app
    core depends only on this interface and stays sandbox-agnostic; concrete providers
    implement it and register via ``@tai42_app.sandboxes.register_sandbox``. A provider that needs
    settings names the unset ones through ``missing_settings``.

    A session belongs to its ledger row, never to the worker that created it: a handle on any
    worker is built from the row, every act of it works there, and each act reads the row anew.
    """

    @abstractmethod
    async def create_session(self, spec: SandboxSessionSpec) -> SandboxSession:
        """Create a session from ``spec`` or REJECT it with :class:`SandboxSpecRejectedError`.

        A spec the operator's policy refuses, or one that needs a facet the provider does not
        offer, is rejected first, whatever holds its key. The key then decides what the create is.
        Over a ``creating`` or ``running`` row it is refused at once with
        :class:`SandboxWorkspaceHeldError`, whatever its spec asks. Over an ``asleep`` row it is
        the wake: the compute comes up over the kept disks with the new spec applied. Over no row
        it is a new session, over the key's kept disks where they stand. An ephemeral spec over an
        ``asleep`` row or kept disks is refused with :class:`SandboxDurabilityChangeError`, and kept
        disks that are not the session's own with :class:`SandboxDiskLostError`.

        A spec naming a prepared environment that is not ready is refused at once with
        :class:`SandboxEnvironmentNotReadyError`. A create another worker took over raises
        :class:`SandboxCreateTakenOverError`. A create that raises keeps the disks.
        """

    @abstractmethod
    async def get_session(self, session_id: str) -> SandboxSession:
        """The handle of the session ``session_id``, rebuilt from its ledger row on any worker.

        Raise :class:`SandboxSessionNotFoundError` if the ledger holds no such row. The handle is
        the row's alone: an act on a compute the provider cannot reach fails at the act.
        """

    @abstractmethod
    async def list_sessions(self) -> list[SandboxSessionInfo]:
        """The observable state of every ledger row."""

    @abstractmethod
    async def sleep_session(self, session_id: str) -> None:
        """Stop the session's compute and keep its disks; the row becomes ``asleep``.

        Idempotent on an ``asleep`` row; a gone row raises :class:`SandboxSessionNotFoundError`.
        An ephemeral session is refused with :class:`SandboxEphemeralSleepError`, a ``creating``
        row with :class:`SandboxSessionBeingCreatedError`.
        """

    @abstractmethod
    async def destroy_session(self, session_id: str, remove_workspace: bool = True) -> None:
        """End the session's compute and every exec in it, and remove its row.

        With ``remove_workspace`` its disks go too; without, a persistent session's are kept.
        Idempotent on an already-gone session; a create still under way is refused with
        :class:`SandboxSessionBeingCreatedError`. A destroy that removed the disks while another
        worker woke the session raises, and can be run again.
        """

    @abstractmethod
    async def remove_workspace(self, workspace_key: str) -> None:
        """Remove the kept disks of a key no ledger row holds.

        Idempotent; refused with :class:`SandboxWorkspaceHeldBySessionError` while a row holds the key.
        """

    @abstractmethod
    async def reap(self) -> list[str]:
        """Sleep or destroy every ``running`` session whose ``expires_at`` passed.

        A persistent session is slept, an ephemeral one destroyed; a session with no TTL is never
        reaped. A command with a timeout moves ``expires_at`` as it starts, to the session's ttl
        after the latest moment it may run to. Returns the ids acted on. A failed act raises
        :class:`SandboxActsFailedError` after the last item, every act tried.
        """

    @abstractmethod
    async def recover_orphans(self) -> list[str]:
        """Reconcile the ledger's rows with the provider's labelled objects, each case one act.

        Each act is logged at warning, naming its object; returns a descriptor of each. A failed act
        raises :class:`SandboxActsFailedError` after the last item, every act tried.
        """

    @abstractmethod
    async def prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        """Prepare ``environment`` once and return its name; a second call with its key prepares nothing."""

    @abstractmethod
    async def list_prepared_environments(self) -> list[PreparedEnvironmentRef]:
        """The prepared environments cached and ready."""

    @abstractmethod
    async def remove_expired_prepared_environments(self) -> list[str]:
        """Remove each prepared environment past its retention that no session row names; return their keys.

        A failed act raises :class:`SandboxActsFailedError` after the last item, every act tried.
        """

    @abstractmethod
    async def capabilities(self) -> ProviderCapabilities:
        """The facets this provider offers as they stand now; a create refuses a spec asking for another."""

    @abstractmethod
    async def refuse_unheld_caps(self, *, cpu: float | None, memory_mb: int | None) -> None:
        """Refuse a cap among the given that this provider cannot hold on a session now; nothing is made.

        The refusal is a :class:`SandboxSpecRejectedError` naming each such cap. A provider whose answer is
        fixed answers from its capabilities. Asked before a profile naming a cap is saved and at every
        session create.
        """

    @property
    @abstractmethod
    def reap_interval_seconds(self) -> float:
        """The provider's configured reap sweep cadence."""
