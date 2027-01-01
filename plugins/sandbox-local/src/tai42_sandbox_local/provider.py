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
The session's root mounts them at ``/workspace`` and at the spec's home path. A prepared environment is
the directory ``<root>/.tai-env/<digest>`` of its key (:mod:`~tai42_sandbox_local.environments`), filled in a
preparation namespace on the ``egress`` tier and mounted read-only at its own path in every session on it.

What it offers: the three tiers, an egress allow-list and internal CIDRs, each enforced by the
namespace's own rules; a prepared environment's ``pip`` and ``npm`` packages, in a directory; isolation
``none`` alone — a session shares the host's filesystem outside its
own disks, as the provider's user reads it; no resource cap. ``spec.image`` is inert: the host is the
runtime.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final, override

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    SANDBOX_DISKS,
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxDisk,
    SandboxDurability,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxIsolation,
    SandboxNetwork,
    SandboxResourceReading,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import (
    ClaimRenewal,
    ComputeHolder,
    ComputeMarkers,
    ComputeState,
    EnvironmentMarkers,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxDiskGoneError,
    SandboxSettings,
    StartedHolder,
    compute_directory_of,
    reach_in_force,
    start_holder,
)
from tai42_kit.sandbox.create_checks import check_prepare_reach, check_reach
from tai42_kit.sandbox.environment import MaterialisationCommand, materialisation_commands
from tai42_kit.sandbox.host_tree_removal import remove_host_tree
from tai42_kit.sandbox.ledger import LedgerClientFactory, SessionRow
from tai42_kit.sandbox.network import ReachPolicy

from tai42_sandbox_local.computes import HostComputes, RecordedHolder, end_compute, record_holder
from tai42_sandbox_local.environments import HostEnvironments, materialise
from tai42_sandbox_local.execs import ComputeExecs
from tai42_sandbox_local.holder import KEEP, READY, HolderPlan, holder_argv, holder_pid
from tai42_sandbox_local.host_tools import HostTools, find_entry_tools, find_host_tools
from tai42_sandbox_local.namespace_entry import NamespaceEntry
from tai42_sandbox_local.network import RESOLVER, attach_pasta, make_rule_door, rule_lists, write_rule_lists
from tai42_sandbox_local.session_root import WORKSPACE_MOUNT, DiskMount, RootPlan
from tai42_sandbox_local.sessions import LocalSandboxSession
from tai42_sandbox_local.settings import SandboxLocalSettings, sandbox_local_settings

logger = logging.getLogger(__name__)

# In a compute directory: the empty directory the session's root is built on, and an ephemeral session's disks.
_ROOT_MOUNT_POINT = "root"
_SCRATCH = "scratch"

_UNCAPPED = "the local provider caps nothing"

_HOLDER_NAME = "the namespace holder"

# The tier a preparation fetches its packages on.
_PREPARATION_TIER: Final[SandboxNetwork] = "egress"


def _durable_disk(root: Path, workspace_key: str, disk: SandboxDisk) -> Path:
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
        """The ``SANDBOX_LOCAL_`` group: its reap interval is this provider's."""
        return self._settings()

    def _root(self) -> Path:
        return Path(self._settings().root).resolve()

    async def capabilities(self) -> ProviderCapabilities:
        """The three tiers and their reach, isolation ``none``, a session's env and a directory environment; no cap."""
        return ProviderCapabilities(
            tiers=frozenset({"none", "internal", "egress"}),
            egress_allow_list=True,
            internal_cidrs=True,
            isolation=frozenset({"none"}),
            create_env=True,
            environment=SandboxEnvironmentCapability(form="directory"),
        )

    # -- the durable disks --------------------------------------------------------

    async def _ready_for_disks(self, spec: SandboxSessionSpec) -> None:
        find_host_tools(spec.network)

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        return os.path.lexists(_durable_disk(self._root(), workspace_key, disk))

    @override
    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        root = self._root()
        path = _durable_disk(root, workspace_key, disk)
        try:
            os.makedirs(root, exist_ok=True)
            os.mkdir(path)
        except FileExistsError:
            return False
        except OSError as exc:
            raise SandboxError(f"the {disk} disk {path} cannot be made: {exc}") from exc
        return True

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        _remove_tree(_durable_disk(self._root(), workspace_key, disk))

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
            for disk in SANDBOX_DISKS:
                if not _durable_disk(root, row.workspace_key, disk).is_dir():
                    raise SandboxDiskGoneError(disk)
        environment_mount = _environment_mount(environment)

        def disks(directory: Path) -> tuple[DiskMount, ...]:
            workspace, home = _session_disks(directory, row.workspace_key, spec.durability)
            if spec.durability == "ephemeral":
                with _step("make the session's scratch"):
                    for disk in (workspace, home):
                        os.makedirs(disk)
            mounts = (DiskMount(str(workspace), WORKSPACE_MOUNT), DiskMount(str(home), spec.home_path))
            return mounts if environment_mount is None else (*mounts, environment_mount)

        return await self._bring_up(
            computes,
            tools,
            markers,
            disks=disks,
            tier=spec.network,
            way_hosts=markers.way_hosts,
            check=lambda reach: check_reach(spec, reach),
        )

    async def _bring_up(
        self,
        computes: HostComputes,
        tools: HostTools,
        markers: ComputeMarkers | EnvironmentMarkers,
        *,
        disks: Callable[[Path], tuple[DiskMount, ...]],
        tier: SandboxNetwork,
        way_hosts: Sequence[str],
        check: Callable[[ReachPolicy], None],
    ) -> ProviderRef:
        """Bring up a compute of ``markers``: its directory, its holder kept with pasta attached, and its rules.

        ``disks`` makes in the compute directory it is given what of the root is its own, and returns
        every directory the root mounts. The rules are those of ``tier`` and ``way_hosts`` under the reach
        in force, which ``check`` may refuse. A step that fails raises naming it, its compute ended.
        """
        root = self._root()
        with _step("make the compute directory"):
            directory = await computes.make(markers)
        ref: ProviderRef = {"dir": str(directory)}
        started: StartedHolder | None = None
        try:
            mounted = disks(directory)
            with _step("make the holder's rule door"):
                make_rule_door(directory)
                os.mkdir(directory / _ROOT_MOUNT_POINT)
            plan = _holder_plan(directory, root, tools, disks=mounted)
            with _step("start the namespace holder"):
                started = await start_holder(
                    holder_argv(tools.unshare, plan),
                    env={},
                    holder_pid=holder_pid,
                    name=_HOLDER_NAME,
                    ready_line=READY,
                    keep_line=KEEP,
                )
            with _step("record the namespace holder"):
                ref = await record_holder(directory, markers, ComputeHolder.of_process(started.pid))
            with _step("keep the namespace holder"):
                started.keep()
            with _step("attach pasta"):
                await attach_pasta(tools.pasta, started.pid)
            await self._write_first_rules(computes, directory, _owner_of(directory, markers), tier, way_hosts, check)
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
        self,
        computes: HostComputes,
        directory: Path,
        owner: str,
        tier: SandboxNetwork,
        way_hosts: Sequence[str],
        check: Callable[[ReachPolicy], None],
    ) -> None:
        """Write the compute's rules under the reach in force, read holding the host's lock a reload writes under.

        ``owner`` names whose namespace it is, in the words a failure names it by.
        """
        async with computes.lock():
            reach = reach_in_force()
            check(reach)
            lists = rule_lists(
                tier, way_hosts=way_hosts, internal_cidrs=self.sandbox_settings().internal_cidrs, reach=reach
            )
            with _step("write the namespace's rules"):
                await write_rule_lists(directory, lists, owner=owner)

    @override
    async def _describe_compute(
        self, provider_ref: ProviderRef
    ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        uncapped = SandboxResourceReading(reason=_UNCAPPED)
        return uncapped, uncapped

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        directory = compute_directory_of(provider_ref)
        workspace, _home = _session_disks(directory, row.workspace_key, row.durability)
        nsenter, setpriv = find_entry_tools()
        return LocalSandboxSession(
            sandbox=self,
            session_id=str(directory),
            entry=_entry_of(provider_ref, _session_owner(row.id), nsenter, setpriv),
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

    # -- the prepared environments -------------------------------------------------

    @override
    async def _prepare_environment(
        self, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal, *, isolation: SandboxIsolation
    ) -> ReadyEnvironment:
        """Make the directory of ``cache_key`` afresh and install ``definition``'s packages in it."""
        tools = find_host_tools(_PREPARATION_TIER)
        root = self._root()
        environments = HostEnvironments(root)
        directory = environments.directory(cache_key)
        commands = materialisation_commands(definition, str(directory))
        if environments.stand(cache_key):
            await renew()
            for removed in await environments.remove(cache_key):
                logger.warning("removed %s, left under the name of the prepared environment %s", removed, cache_key)
        environments.make(cache_key)
        try:
            if commands:
                await self._materialise_in_preparation(
                    HostComputes(root), tools, definition, cache_key, directory, commands, renew
                )
        except BaseException as failed:
            try:
                await environments.remove(cache_key)
            except SandboxError as left:
                failed.add_note(str(left))
            raise
        return ReadyEnvironment(mount=str(directory), provider_ref={"dir": str(directory)})

    async def _materialise_in_preparation(
        self,
        computes: HostComputes,
        tools: HostTools,
        definition: PreparedEnvironment,
        cache_key: str,
        directory: Path,
        commands: Sequence[MaterialisationCommand],
        renew: ClaimRenewal,
    ) -> None:
        """Run ``commands`` in a preparation namespace of ``cache_key`` over ``directory``, ended once they end."""
        markers = EnvironmentMarkers(cache_key=cache_key)
        ref = await self._bring_up(
            computes,
            tools,
            markers,
            disks=lambda _compute: (DiskMount(str(directory), str(directory)),),
            tier=_PREPARATION_TIER,
            way_hosts=(),
            check=lambda reach: check_prepare_reach(definition, reach),
        )
        try:
            entry = _entry_of(ref, _owner_of(compute_directory_of(ref), markers), tools.nsenter, tools.setpriv)
            await materialise(entry, commands, directory=str(directory), path=self._settings().base_path, renew=renew)
        except BaseException as failed:
            try:
                await end_compute(ref)
            except SandboxError as left:
                failed.add_note(str(left))
            raise
        await end_compute(ref)

    @override
    async def _environment_stands(self, cache_key: str, environment: ReadyEnvironment) -> bool:
        return os.path.lexists(HostEnvironments(self._root()).directory(cache_key))

    async def _remove_environment(self, cache_key: str) -> None:
        await HostEnvironments(self._root()).remove(cache_key)

    # -- the listing and the reach -------------------------------------------------

    async def _list_objects(self) -> list[ProviderObject]:
        """The standing computes, the preparations and the environments; this worker's execs in a gone compute end."""
        # Read first: a compute that comes up during the listing is not one that is gone.
        held = list(self._execs)
        root = self._root()
        host_computes = HostComputes(root)
        computes = await host_computes.sessions()
        standing = {compute.directory for compute in computes if compute.state is not ComputeState.DEAD}
        for directory in held:
            if directory not in standing:
                await self._end_execs(directory)
        preparations = await host_computes.preparations()
        return [
            *(compute.listed_object for compute in [*computes, *preparations]),
            *HostEnvironments(root).listed(),
        ]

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
                    await write_rule_lists(directory, lists, owner=_owner_of(directory, markers))
                except SandboxError as failed:
                    logger.warning("the compute %s did not take the reach in force: %s", directory, failed)
                    if markers.row_id is not None:
                        untaken.append(markers.row_id)
        return untaken


def _holder_plan(directory: Path, root: Path, tools: HostTools, *, disks: tuple[DiskMount, ...]) -> HolderPlan:
    """What the holder of the compute ``directory`` sets up: its root over the provider's ``root``, ``disks`` in it."""
    return HolderPlan(
        compute_directory=str(directory),
        root=RootPlan(
            mount_point=str(directory / _ROOT_MOUNT_POINT),
            hidden=str(root),
            disks=disks,
            resolver=RESOLVER,
        ),
        ip=tools.ip,
        pivot_root=tools.pivot_root,
        iptables_restore=tools.iptables_restore,
        ip6tables_restore=tools.ip6tables_restore,
    )


def _owner_of(directory: Path, markers: ComputeMarkers | EnvironmentMarkers) -> str:
    """Whose the namespaces of the compute ``directory`` of ``markers`` are, in the words a failure names them by."""
    if isinstance(markers, EnvironmentMarkers):
        return f"the preparation of {markers.cache_key}"
    if markers.row_id is None:
        return f"the compute {directory}"
    return _session_owner(markers.row_id)


def _session_owner(row_id: str) -> str:
    """Whose the namespaces of the session ``row_id`` are, in the words a failure names them by."""
    return f"session {row_id}"


def _entry_of(provider_ref: ProviderRef, owner: str, nsenter: str, setpriv: str) -> NamespaceEntry:
    """The way into the namespaces of the compute ``provider_ref`` names, ``owner`` naming whose they are."""
    holder = RecordedHolder.of_ref(provider_ref)
    if holder is None:
        raise SandboxError(f"the compute {compute_directory_of(provider_ref)} has no namespace holder")
    return NamespaceEntry(owner=owner, holder=holder, nsenter=nsenter, setpriv=setpriv)


def _environment_mount(environment: ReadyEnvironment | None) -> DiskMount | None:
    """The read-only mount of the prepared environment a session runs on, ``None`` for none."""
    if environment is None:
        return None
    directory = environment.provider_ref.get("dir")
    if not isinstance(directory, str) or environment.mount is None:
        raise SandboxError(f"the prepared environment {environment!r} names no directory of this provider")
    return DiskMount(directory, environment.mount, read_only=True)


def _remove_tree(path: Path) -> None:
    """Remove ``path`` whole; one already gone is the removal done."""
    try:
        remove_host_tree(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SandboxError(f"{path} cannot be removed: {exc}") from exc


# Plain call (not a decorator) so ``LocalSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(LocalSandbox)
