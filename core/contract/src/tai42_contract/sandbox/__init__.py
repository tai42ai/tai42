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
from tai42_contract.sandbox.errors import (
    SandboxActsFailedError,
    SandboxDiskLostError,
    SandboxError,
    SandboxExecTimeoutError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxSessionNotHeldError,
    SandboxSpecRejectedError,
    SandboxUnavailableError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldError,
)
from tai42_contract.sandbox.models import (
    SESSION_MARKER_NAME,
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    PreparedEnvironmentRef,
    SandboxDirEntry,
    SandboxDirEntryKind,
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
    "SESSION_MARKER_NAME",
    "ExecResult",
    "PreparedEnvironment",
    "PreparedEnvironmentPackages",
    "PreparedEnvironmentRef",
    "Sandbox",
    "SandboxActsFailedError",
    "SandboxDirEntry",
    "SandboxDirEntryKind",
    "SandboxDiskLostError",
    "SandboxDurability",
    "SandboxError",
    "SandboxExecHandle",
    "SandboxExecTimeoutError",
    "SandboxFileNotFoundError",
    "SandboxIsADirectoryError",
    "SandboxIsolation",
    "SandboxNetwork",
    "SandboxNotATarStreamError",
    "SandboxPathOutsideWorkspaceError",
    "SandboxPlatformPathError",
    "SandboxPolicy",
    "SandboxPutFileBoundError",
    "SandboxRefusedError",
    "SandboxResourceReading",
    "SandboxSession",
    "SandboxSessionHasNoTtlError",
    "SandboxSessionInfo",
    "SandboxSessionNotFoundError",
    "SandboxSessionNotHeldError",
    "SandboxSessionSpec",
    "SandboxSessionState",
    "SandboxSleepCause",
    "SandboxSpecRejectedError",
    "SandboxStreamChunk",
    "SandboxStreamExit",
    "SandboxUnavailableError",
    "SandboxVerbNotSupportedError",
    "SandboxWorkspaceHeldError",
    "SessionSandbox",
    "isolation_strength",
    "network_openness",
]
