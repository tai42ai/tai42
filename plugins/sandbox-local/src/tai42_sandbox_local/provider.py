"""The local sandbox provider — ``LocalSandbox``: a namespace per session on the host.

Declarations only at import: the concrete :class:`~tai42_kit.sandbox.ManagedSandbox` subclass and its
registration on the global ``tai42_app`` handle. Everything around the runtime — the session ledger,
every verb, the recovery's decisions and the session-create chokepoint — is the kit's; this provider
implements the primitives of the kit's provider seam.

A session's compute is a namespace holder (:mod:`~tai42_sandbox_local.holder`): a process of this
plugin in a user, network, mount and pid namespace of its own, the one process of the session that
holds capabilities. Its compute directory ``<root>/.tai-sandbox/<key>.<8 hex>``
(:mod:`~tai42_sandbox_local.computes`) holds the kit's record naming it, so any worker of the host
reaches it. Every exec enters its namespaces with no capability
(:mod:`~tai42_sandbox_local.namespace_entry`); the holder writes the session's root and its rules, the
rules through its door (:mod:`~tai42_sandbox_local.network`); its death ends every process of the
session.

A key's two durable disks are the host directories ``<root>/tai-sbx.<key>.workspace`` and
``<root>/tai-sbx.<key>.home``; an ephemeral session's are inside its compute directory and go with it.
The session's root mounts them at ``/workspace`` and at the spec's home path.

What it offers: the three tiers, an egress allow-list and internal CIDRs, each enforced by the
namespace's own rules; isolation ``none`` alone — a session shares the host's filesystem outside its
own disks, as the provider's user reads it; no resource cap. ``spec.image`` is inert: the host is the
runtime.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final, Literal

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    ProviderCapabilities,
    SandboxDurability,
    SandboxError,
    SandboxResourceReading,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import (
    ClaimRenewal,
    ComputeHolder,
    ComputeMarkers,
    ComputeState,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxDiskGoneError,
    SandboxSettings,
    compute_directory_of,
    reach_in_force,
)
from tai42_kit.sandbox.create_checks import check_reach
from tai42_kit.sandbox.ledger import LedgerClientFactory, SessionRow
from tai42_kit.sandbox.network import ReachPolicy

from tai42_sandbox_local.computes import HostComputes, RecordedHolder, end_compute, record_holder
from tai42_sandbox_local.execs import ComputeExecs
from tai42_sandbox_local.holder import HolderPlan
from tai42_sandbox_local.holder_start import StartedHolder, start_holder
from tai42_sandbox_local.host_tools import HostTools, find_entry_tools, find_host_tools
from tai42_sandbox_local.namespace_entry import NamespaceEntry
from tai42_sandbox_local.network import RESOLVER, attach_pasta, make_rule_door, rule_lists, write_rule_lists
from tai42_sandbox_local.session_root import WORKSPACE_MOUNT, DiskMount, RootPlan
from tai42_sandbox_local.sessions import LocalSandboxSession
from tai42_sandbox_local.settings import SandboxLocalSettings, sandbox_local_settings

logger = logging.getLogger(__name__)

type _Disk = Literal["workspace", "home"]

_DISKS: Final[tuple[_Disk, ...]] = ("workspace", "home")

# In a compute directory: the empty directory the session's root is built on, and an ephemeral session's disks.
_ROOT_MOUNT_POINT = "root"
_SCRATCH = "scratch"

_UNCAPPED = "the local provider caps nothing"


def _durable_disk(root: Path, workspace_key: str, disk: _Disk) -> Path:
    """A key's durable disk: ``.`` joins the key, which no key holds, to the disk's name."""
    return root / f"tai-sbx.{workspace_key}.{disk}"


def _session_disks(directory: Path, workspace_key: str, durability: SandboxDurability) -> tuple[Path, Path]:
    """The workspace and the home of the session whose compute directory is ``directory``."""
    if durability == "ephemeral":
        return directory / _SCRATCH / "workspace", directory / _SCRATCH / "home"
    root = directory.parent.parent
    return _durable_disk(root, workspace_key, "workspace"), _durable_disk(root, workspace_key, "home")


@contextmanager
def _step(what: str) -> Iterator[None]:
    """Fail as the step ``what`` of the create that could not be done."""
    try:
        yield
    except Exception as error:
        raise SandboxError(f"the local provider could not {what}: {error}") from error


class LocalSandbox(ManagedSandbox):
    """The local sandbox provider: each session's processes in namespaces of their own on the host."""

    def __init__(
        self, *, ledger_client: LedgerClientFactory | None = None, settings: SandboxSettings | None = None
    ) -> None:
        """Bind the kit base; this worker has started no exec yet."""
        super().__init__(ledger_client=ledger_client, settings=settings)
        # This worker's execs in each compute, by compute directory, until the compute ends here.
        self._execs: dict[Path, ComputeExecs] = {}

    def _settings(self) -> SandboxLocalSettings:
        """Read the provider settings live: ``root`` is recycle-class, read at each act."""
        return sandbox_local_settings()

    def dispatch_settings(self) -> SandboxLocalSettings:
        """The ``SANDBOX_LOCAL_`` group: its exec default and reap interval are this provider's."""
        return self._settings()

    def _root(self) -> Path:
        return Path(self._settings().root).resolve()

    async def capabilities(self) -> ProviderCapabilities:
        """The three tiers and their reach, isolation ``none`` and a session's env; no cap."""
        return ProviderCapabilities(
            tiers=frozenset({"none", "internal", "egress"}),
            egress_allow_list=True,
            internal_cidrs=True,
            isolation=frozenset({"none"}),
            create_env=True,
        )

    # -- the durable disks --------------------------------------------------------

    async def _ensure_disks(self, workspace_key: str, spec: SandboxSessionSpec) -> None:
        find_host_tools(spec.network)
        root = self._root()
        made: list[Path] = []
        try:
            for disk in _DISKS:
                path = _durable_disk(root, workspace_key, disk)
                try:
                    os.makedirs(root, exist_ok=True)
                    os.mkdir(path, 0o700)
                except FileExistsError:
                    continue
                except OSError as exc:
                    raise SandboxError(f"the {disk} disk {path} cannot be made: {exc}") from exc
                made.append(path)
        except BaseException as failed:
            for path in made:
                try:
                    _remove_tree(path)
                except SandboxError as left:
                    failed.add_note(str(left))
            raise

    async def _remove_disks(self, workspace_key: str) -> None:
        root = self._root()
        failures: list[SandboxError] = []
        for disk in _DISKS:
            try:
                _remove_tree(_durable_disk(root, workspace_key, disk))
            except SandboxError as failed:
                failures.append(failed)
        if failures:
            first, *others = failures
            for other in others:
                first.add_note(str(other))
            raise first

    # -- the compute --------------------------------------------------------------

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        tools = find_host_tools(spec.network)
        root = self._root()
        computes = HostComputes(root)
        markers = ComputeMarkers.of_session(
            workspace_key=row.workspace_key, row_id=row.id, spec=spec, way_hosts=tuple(way_host_addresses)
        )
        await computes.end_leftovers(markers, renew)
        if spec.durability == "persistent":
            for disk in _DISKS:
                if not _durable_disk(root, row.workspace_key, disk).is_dir():
                    raise SandboxDiskGoneError(disk)
        with _step("make the compute directory"):
            directory = await computes.make(markers)
        ref: ProviderRef = {"dir": str(directory)}
        started: StartedHolder | None = None
        try:
            workspace, home = _session_disks(directory, row.workspace_key, spec.durability)
            if spec.durability == "ephemeral":
                with _step("make the session's scratch"):
                    for disk in (workspace, home):
                        os.makedirs(disk, 0o700)
            with _step("make the holder's rule door"):
                make_rule_door(directory)
                os.mkdir(directory / _ROOT_MOUNT_POINT)
            plan = _holder_plan(directory, root, tools, workspace=workspace, home=home, home_path=spec.home_path)
            with _step("start the namespace holder"):
                started = await start_holder(tools.unshare, plan)
            with _step("record the namespace holder"):
                ref = await record_holder(directory, markers, ComputeHolder.of_process(started.pid))
            with _step("keep the namespace holder"):
                started.keep()
            with _step("attach pasta"):
                await attach_pasta(tools.pasta, started.pid)
            await self._write_first_rules(computes, directory, spec, markers)
        except BaseException as failed:
            try:
                if started is not None and RecordedHolder.of_ref(ref) is None:
                    await started.kill()
                await end_compute(ref)
            except SandboxError as left:
                failed.add_note(str(left))
            raise
        return ref

    async def _write_first_rules(
        self, computes: HostComputes, directory: Path, spec: SandboxSessionSpec, markers: ComputeMarkers
    ) -> None:
        """Write the session's rules under the reach in force, read holding the host's lock a reload writes under."""
        async with computes.lock():
            reach = reach_in_force()
            check_reach(spec, reach)
            lists = rule_lists(
                spec.network,
                way_hosts=markers.way_hosts,
                internal_cidrs=self.sandbox_settings().internal_cidrs,
                reach=reach,
            )
            with _step("write the session's rules"):
                await write_rule_lists(directory, lists)

    async def _describe_compute(
        self, provider_ref: ProviderRef
    ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        uncapped = SandboxResourceReading(reason=_UNCAPPED)
        return uncapped, uncapped

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        directory = compute_directory_of(provider_ref)
        holder = RecordedHolder.of_ref(provider_ref)
        if holder is None:
            raise SandboxError(f"the compute {directory} has no namespace holder")
        workspace, _home = _session_disks(directory, row.workspace_key, row.durability)
        nsenter, setpriv = find_entry_tools()
        return LocalSandboxSession(
            sandbox=self,
            session_id=str(directory),
            entry=NamespaceEntry(session=str(directory), holder=holder, nsenter=nsenter, setpriv=setpriv),
            workspace_disk=os.path.realpath(workspace),
            home_path=row.home_path,
            base_path=self._settings().base_path,
            execs=self._execs.setdefault(directory, ComputeExecs(str(directory))),
        )

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        # A compute another worker already removed still has this worker's execs to end.
        await self._end_execs(compute_directory_of(provider_ref))
        return await end_compute(provider_ref)

    async def _end_execs(self, directory: Path) -> None:
        """End this worker's execs in the compute ``directory``; a kill that fails leaves them held here."""
        execs = self._execs.get(directory)
        if execs is None:
            return
        await execs.end()
        self._execs.pop(directory, None)

    # -- the listing and the reach -------------------------------------------------

    async def _list_objects(self) -> list[ProviderObject]:
        """The standing computes; this worker's execs in one that is gone are ended."""
        # Read first: a compute that comes up during the listing is not one that is gone.
        held = list(self._execs)
        computes = await HostComputes(self._root()).sessions()
        standing = {compute.directory for compute in computes}
        for directory in held:
            if directory not in standing:
                await self._end_execs(directory)
        return [compute.listed_object for compute in computes]

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        computes = HostComputes(self._root())
        held = [
            (compute.directory, markers)
            for compute in await computes.sessions()
            if compute.state is ComputeState.HELD and isinstance(markers := compute.record.markers, ComputeMarkers)
        ]
        internal_cidrs = self.sandbox_settings().internal_cidrs
        untaken: list[str] = []
        async with computes.lock():
            for directory, markers in held:
                lists = rule_lists(
                    markers.network, way_hosts=markers.way_hosts, internal_cidrs=internal_cidrs, reach=reach
                )
                try:
                    await write_rule_lists(directory, lists)
                except SandboxError as failed:
                    logger.warning("the compute %s did not take the reach in force: %s", directory, failed)
                    if markers.row_id is not None:
                        untaken.append(markers.row_id)
        return untaken


def _holder_plan(
    directory: Path, root: Path, tools: HostTools, *, workspace: Path, home: Path, home_path: str
) -> HolderPlan:
    """What the holder of the compute ``directory`` sets up: the session's root over the provider's ``root``."""
    return HolderPlan(
        compute_directory=str(directory),
        root=RootPlan(
            mount_point=str(directory / _ROOT_MOUNT_POINT),
            hidden=str(root),
            disks=(DiskMount(str(workspace), WORKSPACE_MOUNT), DiskMount(str(home), home_path)),
            resolver=RESOLVER,
        ),
        ip=tools.ip,
        pivot_root=tools.pivot_root,
        iptables_restore=tools.iptables_restore,
        ip6tables_restore=tools.ip6tables_restore,
    )


def _remove_tree(path: Path) -> None:
    """Remove ``path`` whole; one already gone is the removal done."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SandboxError(f"{path} cannot be removed: {exc}") from exc


# Plain call (not a decorator) so ``LocalSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(LocalSandbox)
