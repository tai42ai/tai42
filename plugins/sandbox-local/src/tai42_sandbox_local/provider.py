"""The direct/host sandbox provider — ``LocalSandbox``.

Declarations only at import: the concrete :class:`~tai42_kit.sandbox.ManagedSandbox`
subclass and its registration on the global ``tai42_app`` handle. Everything
host-shaped around the runtime — the durable session ledger, TTL bookkeeping, every verb,
the recovery's decisions, and the session-create POLICY CHOKEPOINT — comes from the shared
kit base; this provider implements only the primitives of the kit's provider seam.

Every session's compute, persistent or ephemeral, is a compute directory
``.tai-sandbox/<key>.<suffix>`` under the root, the suffix minted per compute, holding the kit's
host-process compute record with the creating worker's process as the holder, and the session's
facts (:mod:`~tai42_kit.sandbox.host_session_facts`), from which any worker builds the runtime
session. An ephemeral session's workspace is a fresh scratch directory inside its compute directory
and dies with it; a persistent session's workspace is ``<root>/<key>`` with its sidecar
``.tai-sandbox/<key>.json``, kept disks, never listed. The listing is the kit's reading of the
compute directories' records, so a crashed worker's computes read dead and go with the listing.
An exec is a child of the worker that started it: a compute's end on another worker leaves it
running until this worker's next listing, or its own timeout.

WHAT IT OFFERS: this direct-host provider gives NO isolation and confines NO network, so its
capabilities declare EXACTLY what it can honestly enforce and the kit refuses the rest at create,
never silently degrading —

- isolation ``"none"`` alone: no namespace/container/VM machinery;
- network ``"egress"`` alone: a bare host process cannot be confined to no-network or
  internal-only, nor held to an egress allow-list;
- no resource cap: the direct mode has no cgroup/rlimit cap machinery;
- no prepared environment.

A spec's ``home_path`` is refused here, before anything is made: a bare host process sees the
host's own filesystem, so no path of it can be a session's own home.

``spec.image`` is INERT — the host itself is the execution environment (the operator installs the
runtime on the host); the requested reference is recorded in the sidecar metadata for
traceability, never used to govern the runtime.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    ProviderCapabilities,
    SandboxError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    ClaimRenewal,
    ComputeMarkers,
    ListedCompute,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    SandboxDiskGoneError,
    SandboxSettings,
    SessionFacts,
    StandingCompute,
    compute_directory_of,
    destroy_recorded_compute,
    list_compute_directories,
    list_compute_objects,
    make_compute_directory,
    read_session_facts,
    remove_compute_directory,
    write_session_facts,
)
from tai42_kit.sandbox.ledger import LedgerClientFactory, SessionRow

from tai42_sandbox_local.execs import ComputeExecs
from tai42_sandbox_local.sessions import LocalSandboxSession
from tai42_sandbox_local.settings import SandboxLocalSettings, sandbox_local_settings

logger = logging.getLogger(__name__)

# The control directory under the root: the compute directories and the disks' sidecars. The
# workspace-key charset forbids a leading dot, so it can never be a real workspace name, and a
# dot, so a compute directory's name never meets a sidecar's.
_CONTROL_SUBDIR = ".tai-sandbox"


def _compute_parent(root: str) -> Path:
    return Path(root, _CONTROL_SUBDIR)


def _workspace_disk(root: str, workspace_key: str) -> Path:
    return Path(root, workspace_key)


def _sidecar(root: str, workspace_key: str) -> Path:
    return _compute_parent(root) / f"{workspace_key}.json"


class LocalSandbox(ManagedSandbox):
    """Direct/host sandbox provider: runs a session's code as a plain host subprocess.

    No container, no isolation. The operator picks this execution mode by installing
    this provider instead of a container provider; there is no dual code path in the
    consumers.
    """

    def __init__(
        self, *, ledger_client: LedgerClientFactory | None = None, settings: SandboxSettings | None = None
    ) -> None:
        """Bind the kit base; this worker has started no exec yet."""
        super().__init__(ledger_client=ledger_client, settings=settings)
        # This worker's execs in each compute, by compute directory, until the compute ends here.
        self._execs: dict[Path, ComputeExecs] = {}

    def _settings(self) -> SandboxLocalSettings:
        """Read the provider settings LIVE.

        ``root`` is recycle-class, so a settings epoch flip is honored on the next create
        rather than frozen at import.
        """
        return sandbox_local_settings()

    def dispatch_settings(self) -> SandboxLocalSettings:
        """The ``SANDBOX_LOCAL_`` group: its exec default and reap interval are this provider's."""
        return self._settings()

    async def capabilities(self) -> ProviderCapabilities:
        """The one tier and the one isolation level of a bare host process, and a session's env."""
        return ProviderCapabilities(tiers=frozenset({"egress"}), isolation=frozenset({"none"}), create_env=True)

    def _refuse_home(self, spec: SandboxSessionSpec) -> None:
        raise SandboxSpecRejectedError(
            f"provider cannot honor home_path {spec.home_path!r}: the direct/host provider runs every process on the "
            "host's own filesystem and cannot give a session a home of its own (use a container provider)"
        )

    # -- the durable disks --------------------------------------------------------

    async def _ensure_disks(self, workspace_key: str, spec: SandboxSessionSpec) -> None:
        self._refuse_home(spec)
        self._make_workspace_disk(workspace_key, spec)

    def _make_workspace_disk(self, workspace_key: str, spec: SandboxSessionSpec) -> None:
        """Make the named workspace directory and its sidecar where none stand; one it half-made it removes."""
        root = self._settings().root
        disk = _workspace_disk(root, workspace_key)
        stood = disk.is_dir()
        self._make_directory(disk, root)
        try:
            self._write_sidecar(root, workspace_key, spec)
        except SandboxError as failed:
            if not stood:
                try:
                    self._remove_tree(str(disk))
                except SandboxError as left:
                    failed.add_note(str(left))
            raise

    def _make_directory(self, path: Path, root: str) -> None:
        """Create ``path`` idempotently, or raise a typed error naming the root.

        NEVER a silent downgrade to a scratch dir.
        """
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            raise SandboxError(f"sandbox workspace root {root!r} is not writable: {exc}") from exc

    def _write_sidecar(self, root: str, workspace_key: str, spec: SandboxSessionSpec) -> None:
        """Persist a persistent workspace's origin OUTSIDE the workspace tree, which stays pristine for the agent.

        A pre-existing sidecar is left as-is.
        """
        path = _sidecar(root, workspace_key)
        self._make_directory(path.parent, root)
        payload = {
            "workspace_key": workspace_key,
            "durability": spec.durability,
            "created_at": datetime.now(UTC).isoformat(),
            # The requested image is INERT under this provider but recorded verbatim so
            # the durable workspace's traceability shows what the consumer asked for.
            "image": spec.image,
            "labels": dict(spec.labels),
        }
        if path.exists():
            return
        try:
            path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError as exc:
            failed = SandboxError(f"sandbox workspace root {root!r} is not writable: {exc}")
            try:
                self._remove_file(str(path))
            except SandboxError as left:
                failed.add_note(str(left))
            raise failed from exc

    async def _remove_disks(self, workspace_key: str) -> None:
        root = self._settings().root
        self._remove_tree(str(_workspace_disk(root, workspace_key)))
        self._remove_file(str(_sidecar(root, workspace_key)))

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

    # -- the compute --------------------------------------------------------------

    async def _create_compute(
        self, row: SessionRow, spec: SandboxSessionSpec, way_host_addresses: Sequence[str], renew: ClaimRenewal
    ) -> ProviderRef:
        self._refuse_home(spec)
        return await self._make_compute(row, spec, way_host_addresses, renew)

    async def _make_compute(
        self, row: SessionRow, spec: SandboxSessionSpec, way_host_addresses: Sequence[str], renew: ClaimRenewal
    ) -> ProviderRef:
        """Make the compute directory of ``row``'s session, held by this process, with the session's facts in it."""
        settings = self._settings()
        parent = _compute_parent(settings.root)
        disk = _workspace_disk(settings.root, row.workspace_key)
        if spec.durability == "persistent" and not disk.is_dir():
            raise SandboxDiskGoneError("workspace")
        await self._remove_leftovers(parent, row.workspace_key, renew)
        markers = ComputeMarkers.of_session(
            workspace_key=row.workspace_key, row_id=row.id, spec=spec, way_hosts=tuple(way_host_addresses)
        )
        made = await make_compute_directory(parent, markers, end_holder=self._end_held_compute)
        facts = SessionFacts(
            workspace_path=os.path.realpath(disk if made.scratch is None else made.scratch),
            env={"PATH": SecretStr(settings.base_path), **spec.env},
        )
        try:
            write_session_facts(made.directory, facts)
        except SandboxError as failed:
            try:
                await remove_compute_directory(made.directory, end_holder=self._end_held_compute)
            except SandboxError as left:
                failed.add_note(str(left))
            raise
        return made.provider_ref

    async def _remove_leftovers(self, parent: Path, workspace_key: str, renew: ClaimRenewal) -> None:
        """Remove every compute standing on ``workspace_key``: what a creator that stopped left behind.

        The caller's claim is renewed first, so a creator whose claim lapsed removes nothing.
        """
        leftovers = [
            directory
            for directory in list_compute_directories(parent)
            if directory.name.partition(".")[0] == workspace_key
        ]
        if leftovers:
            await renew()
        for directory in leftovers:
            if await remove_compute_directory(directory, end_holder=self._end_held_compute):
                logger.warning("removed the compute %s left on workspace %s", directory, workspace_key)

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        directory = compute_directory_of(provider_ref)
        facts = read_session_facts(directory)
        return LocalSandboxSession(
            sandbox=self,
            session_id=str(directory),
            workspace_path=facts.workspace_path,
            home_path=row.home_path,
            base_env=facts.env,
            execs=self._execs.setdefault(directory, ComputeExecs(str(directory))),
        )

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        # A compute another worker already removed still has this worker's execs to end.
        await self._end_execs(compute_directory_of(provider_ref))
        return await destroy_recorded_compute(provider_ref, end_holder=self._end_held_compute)

    async def _end_held_compute(self, compute: StandingCompute) -> None:
        """The end of a held compute this worker can make: its own execs in it."""
        await self._end_execs(compute.directory)

    async def _end_execs(self, directory: Path) -> None:
        """End this worker's execs in the compute ``directory``; a kill that fails leaves them held here."""
        execs = self._execs.get(directory)
        if execs is None:
            return
        await execs.end()
        self._execs.pop(directory, None)

    # -- the listing ---------------------------------------------------------------

    async def _list_objects(self) -> list[ProviderObject]:
        """The standing computes, as the kit's records read; this worker's execs in one that is gone are ended."""
        # Read first: a compute that comes up during the listing is not one that is gone.
        held = list(self._execs)
        objects = await list_compute_objects(_compute_parent(self._settings().root), end_holder=self._end_held_compute)
        standing = {compute_directory_of(obj.provider_ref) for obj in objects if isinstance(obj, ListedCompute)}
        for directory in held:
            if directory not in standing:
                await self._end_execs(directory)
        return objects


# Plain call (not a decorator) so ``LocalSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(LocalSandbox)
