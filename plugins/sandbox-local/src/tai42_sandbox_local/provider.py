"""The direct/host sandbox provider — ``LocalSandbox``.

Declarations only at import: the concrete :class:`~tai42_kit.sandbox.ManagedSandbox`
subclass and its registration on the global ``tai42_app`` handle. Everything
host-shaped around the runtime — the durable session ledger, TTL bookkeeping, every verb,
the recovery's decisions, and the session-create POLICY CHOKEPOINT — comes from the shared
kit base; this provider implements only its runtime primitives: a session's create and
destroy, the listing of its computes and the destroy of a listed one.

Every session's compute, persistent or ephemeral, is a compute directory
``.tai-sandbox/<key>.<suffix>`` under the root, the suffix minted per compute, holding the kit's
host-process compute record with this worker's process as the holder: the one process that holds
a local session's compute, its execs its children. An ephemeral session's workspace is a fresh
scratch directory inside its compute directory and dies with it; a persistent session's workspace
is ``<root>/<key>`` with its sidecar ``.tai-sandbox/<key>.json``, kept disks, never listed. The
listing is the kit's reading of the compute directories' records, so a crashed worker's computes
read dead and go with the listing. A destroy, a sleep or a reap from another worker ends the row's
listed objects, not the holding worker's execs, which end when that worker next reads the row or
at their own timeouts.

PROVIDER-CAPABILITY HALF of the policy (the kit seam already enforced the operator
policy floor/ceiling before the primitive runs): this direct-host provider gives
NO isolation and confines NO network, so it accepts EXACTLY what it can honestly
enforce and REJECTS the rest LOUDLY, never silently degrading —

- isolation ``"none"`` accepted; ``"container"`` / ``"vm"`` rejected (no
  namespace/container/VM machinery — a silent downgrade would be the exact
  isolation-loss the floor rule forbids);
- network ``"egress"`` accepted; ``"none"`` / ``"internal"`` rejected (a bare host
  process cannot be confined to no-network / internal-only without machinery this
  mode deliberately omits);
- a resource cap (``cpu`` / ``memory_mb``) rejected (the direct mode has no
  cgroup/rlimit cap machinery);
- a ``home_path`` rejected (the direct mode mounts no second disk), and a
  ``prepared_environment`` (it prepares none);
- ``spec.image`` is INERT — the host itself is the execution environment (the
  operator installs the runtime on the host); the requested reference is recorded
  in the sidecar metadata for traceability, never used to govern the runtime.
"""

from __future__ import annotations

import json
import os
import shutil
import weakref
from datetime import UTC, datetime
from pathlib import Path

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    SandboxError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    LabelledObject,
    ManagedSandbox,
    ManagedSandboxSession,
    SandboxSettings,
    StandingCompute,
    destroy_compute_object,
    list_compute_objects,
    make_compute_directory,
    remove_compute_directory,
)
from tai42_kit.sandbox.ledger import LedgerClientFactory

from tai42_sandbox_local.sessions import LocalSandboxSession
from tai42_sandbox_local.settings import SandboxLocalSettings, sandbox_local_settings

# The control directory under the root: the compute directories and the disks' sidecars. The
# workspace-key charset forbids a leading dot, so it can never be a real workspace name, and a
# dot, so a compute directory's name never meets a sidecar's.
_CONTROL_SUBDIR = ".tai-sandbox"


def _compute_parent(root: str) -> Path:
    return Path(root, _CONTROL_SUBDIR)


class LocalSandbox(ManagedSandbox):
    """Direct/host sandbox provider: runs a session's code as a plain host subprocess.

    No container, no isolation. The operator picks this execution mode by installing
    this provider instead of a container provider; there is no dual code path in the
    consumers.
    """

    def __init__(
        self, *, ledger_client: LedgerClientFactory | None = None, settings: SandboxSettings | None = None
    ) -> None:
        """Bind the kit base; this worker holds no compute yet."""
        super().__init__(ledger_client=ledger_client, settings=settings)
        # This worker's runtime session of each compute directory it holds, while the session lives.
        self._held_computes: weakref.WeakValueDictionary[str, LocalSandboxSession] = weakref.WeakValueDictionary()

    def _settings(self) -> SandboxLocalSettings:
        """Read the provider settings LIVE.

        ``root`` is recycle-class, so a settings epoch flip is honored on the next create
        rather than frozen at import.
        """
        return sandbox_local_settings()

    def dispatch_settings(self) -> SandboxLocalSettings:
        """The ``SANDBOX_LOCAL_`` group: its exec default and reap interval are this provider's."""
        return self._settings()

    # -- create -------------------------------------------------------------------

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        self._reject_unenforceable(spec)
        settings = self._settings()
        root = settings.root
        key = spec.workspace_key
        if key is None:
            raise SandboxError("a policy-resolved sandbox spec reached the provider with no workspace_key")

        sidecar_path: str | None = None
        disk = os.path.join(root, key)
        if spec.durability == "persistent":
            self._make_workspace(disk, root)
            sidecar_path = self._write_sidecar(root, spec)
        made = await make_compute_directory(_compute_parent(root), spec, end_holder=self._end_held_compute)
        workspace_dir = disk if made.scratch is None else str(made.scratch)

        session = LocalSandboxSession(
            sandbox=self,
            session_id=str(made.directory),
            workspace_path=os.path.realpath(workspace_dir),
            durability=spec.durability,
            base_path=settings.base_path,
            spec_env=dict(spec.env),
            sidecar_path=sidecar_path,
        )
        self._held_computes[session.id] = session
        return session

    def _reject_unenforceable(self, spec: SandboxSessionSpec) -> None:
        """REJECT loudly every spec facet this direct-host provider cannot honor.

        ``spec`` arrives policy-resolved, so ``isolation`` is the concrete effective
        tier (never ``None``).
        """
        if spec.isolation != "none":
            raise SandboxSpecRejectedError(
                f"provider cannot enforce: isolation {spec.isolation!r} — the direct/host provider "
                "gives no isolation and never downgrades a container/vm request to a bare host process "
                "(use a container provider for enforced isolation)"
            )
        if spec.network != "egress":
            raise SandboxSpecRejectedError(
                f"provider cannot enforce: network {spec.network!r} — the direct/host provider runs on the "
                "host network and cannot confine a bare host process to none/internal (use a container "
                "provider for network lockdown)"
            )
        if spec.cpu is not None or spec.memory_mb is not None:
            raise SandboxSpecRejectedError(
                "provider cannot enforce: a cpu/memory_mb cap — the direct/host provider has no "
                "cgroup/rlimit cap machinery and never runs a capped request uncapped"
            )
        if spec.prepared_environment is not None:
            raise SandboxSpecRejectedError(
                "provider cannot honor prepared_environment: the direct/host provider prepares no environment"
            )
        if spec.home_path is not None:
            raise SandboxSpecRejectedError(
                f"provider cannot honor home_path {spec.home_path!r}: the direct/host provider mounts "
                "the one workspace disk and no home disk"
            )

    def _make_workspace(self, path: str, root: str) -> None:
        """Create ``path`` idempotently (adopt-on-race), or raise a typed error naming the root.

        NEVER a silent downgrade to a scratch dir.
        """
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            raise SandboxError(f"sandbox workspace root {root!r} is not writable: {exc}") from exc

    def _write_sidecar(self, root: str, spec: SandboxSessionSpec) -> str:
        """Persist a persistent session's kit label set OUTSIDE the workspace tree.

        The workspace stays pristine for the agent and an orphan sweep after a recycle can
        rediscover the durable workspace. A pre-existing sidecar is left as-is
        (adopt-on-race).
        """
        sidecar_dir = str(_compute_parent(root))
        self._make_workspace(sidecar_dir, root)
        sidecar_path = os.path.join(sidecar_dir, f"{spec.workspace_key}.json")
        if os.path.exists(sidecar_path):
            return sidecar_path
        payload = {
            "workspace_key": spec.workspace_key,
            "durability": spec.durability,
            "created_at": datetime.now(UTC).isoformat(),
            # The requested image is INERT under this provider but recorded verbatim so
            # the durable workspace's traceability shows what the consumer asked for.
            "image": spec.image,
            "labels": dict(spec.labels),
        }
        try:
            with open(sidecar_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
        except OSError as exc:
            raise SandboxError(f"sandbox workspace root {root!r} is not writable: {exc}") from exc
        return sidecar_path

    # -- teardown -----------------------------------------------------------------

    async def _destroy_session_resources(self, session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        local = self._as_local(session)
        await local.terminate_handles()
        # The compute directory, an ephemeral session's scratch inside, goes on BOTH paths.
        await remove_compute_directory(Path(local.id), end_holder=self._end_held_compute)
        if remove_workspace and local.durability == "persistent":
            self._remove_tree(local.workspace_path)
            if local.sidecar_path is not None:
                self._remove_file(local.sidecar_path)

    def _as_local(self, session: ManagedSandboxSession) -> LocalSandboxSession:
        if not isinstance(session, LocalSandboxSession):  # pragma: no cover - the base only holds our sessions
            raise SandboxError("sandbox teardown received a foreign session type")
        return session

    def _remove_tree(self, path: str) -> None:
        """Remove a directory tree.

        A missing directory is the contract's idempotent no-op; a genuine OSError (e.g. a
        permission failure) still raises typed.
        """
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SandboxError(f"sandbox teardown failed to remove {path!r}: {exc}") from exc

    def _remove_file(self, path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SandboxError(f"sandbox teardown failed to remove {path!r}: {exc}") from exc

    # -- the listing ---------------------------------------------------------------

    async def _list_labelled_objects(self) -> list[LabelledObject]:
        return await list_compute_objects(_compute_parent(self._settings().root), end_holder=self._end_held_compute)

    async def _destroy_labelled_object(self, obj: LabelledObject) -> bool:
        return await destroy_compute_object(obj, end_holder=self._end_held_compute)

    async def _end_held_compute(self, compute: StandingCompute) -> None:
        """End this worker's execs in a held compute, where this worker holds it."""
        session = self._held_computes.pop(str(compute.directory), None)
        if session is not None:
            await session.terminate_handles()


# Plain call (not a decorator) so ``LocalSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(LocalSandbox)
