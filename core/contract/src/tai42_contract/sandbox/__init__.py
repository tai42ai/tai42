"""Sandbox contract.

Exposes the neutral session models, the resolved :class:`SandboxPolicy`, the error family, and
the :class:`Sandbox` / :class:`SandboxSession` / :class:`SessionSandbox` / :class:`SandboxExecHandle` ABCs.

WHAT THE CONTRACT CARRIES: the shape of a session request/result, the security
policy the kit enforces, the failure family, and the provider face — no logic.
WHAT THE KIT OWNS: the durable session ledger and its claims, TTL/reap bookkeeping,
the session handle with the exec and transfer bounds, and the session-create policy
chokepoint (a ``Sandbox`` base a provider extends). WHAT A PROVIDER IMPLEMENTS: only its
runtime I/O — creating session resources and running ``exec`` / file transfers against them.
"""

from __future__ import annotations

from tai42_contract.sandbox.base import Sandbox, SandboxExecHandle, SandboxSession, SessionSandbox
from tai42_contract.sandbox.capabilities import (
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxEnvironmentForm,
)
from tai42_contract.sandbox.errors import (
    SandboxActsFailedError,
    SandboxCreateTakenOverError,
    SandboxDiskLostError,
    SandboxDurabilityChangeError,
    SandboxEnvironmentNotReadyError,
    SandboxEphemeralSleepError,
    SandboxError,
    SandboxExecTimeoutError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSessionBeingCreatedError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxSessionNotRunningError,
    SandboxSpecRejectedError,
    SandboxTarMemberOutsideWorkspaceError,
    SandboxUnavailableError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldBySessionError,
    SandboxWorkspaceHeldError,
)
from tai42_contract.sandbox.models import (
    SANDBOX_DISKS,
    SESSION_MARKER_NAME,
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    PreparedEnvironmentRef,
    SandboxDirEntry,
    SandboxDirEntryKind,
    SandboxDisk,
    SandboxDurability,
    SandboxIsolation,
    SandboxNetwork,
    SandboxResourceReading,
    SandboxSessionInfo,
    SandboxSessionSpec,
    SandboxSessionState,
    SandboxSleepCause,
    SandboxStreamChunk,
    SandboxStreamExit,
)
from tai42_contract.sandbox.policy import (
    SandboxPolicy,
    isolation_strength,
    network_openness,
)

__all__ = [
    "SANDBOX_DISKS",
    "SESSION_MARKER_NAME",
    "ExecResult",
    "PreparedEnvironment",
    "PreparedEnvironmentPackages",
    "PreparedEnvironmentRef",
    "ProviderCapabilities",
    "Sandbox",
    "SandboxActsFailedError",
    "SandboxCreateTakenOverError",
    "SandboxDirEntry",
    "SandboxDirEntryKind",
    "SandboxDisk",
    "SandboxDiskLostError",
    "SandboxDurability",
    "SandboxDurabilityChangeError",
    "SandboxEnvironmentCapability",
    "SandboxEnvironmentForm",
    "SandboxEnvironmentNotReadyError",
    "SandboxEphemeralSleepError",
    "SandboxError",
    "SandboxExecHandle",
    "SandboxExecTimeoutError",
    "SandboxFileNotFoundError",
    "SandboxIsADirectoryError",
    "SandboxIsolation",
    "SandboxNetwork",
    "SandboxNotADirectoryError",
    "SandboxNotATarStreamError",
    "SandboxPathOutsideWorkspaceError",
    "SandboxPlatformPathError",
    "SandboxPolicy",
    "SandboxPutFileBoundError",
    "SandboxRefusedError",
    "SandboxResourceReading",
    "SandboxSession",
    "SandboxSessionBeingCreatedError",
    "SandboxSessionHasNoTtlError",
    "SandboxSessionInfo",
    "SandboxSessionNotFoundError",
    "SandboxSessionNotRunningError",
    "SandboxSessionSpec",
    "SandboxSessionState",
    "SandboxSleepCause",
    "SandboxSpecRejectedError",
    "SandboxStreamChunk",
    "SandboxStreamExit",
    "SandboxTarMemberOutsideWorkspaceError",
    "SandboxUnavailableError",
    "SandboxVerbNotSupportedError",
    "SandboxWorkspaceHeldBySessionError",
    "SandboxWorkspaceHeldError",
    "SessionSandbox",
    "isolation_strength",
    "network_openness",
]
