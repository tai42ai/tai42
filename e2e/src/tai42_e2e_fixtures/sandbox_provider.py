"""A process-based FAKE sandbox provider the deterministic e2e sandbox suites ride.

Built on :class:`~tai42_kit.sandbox.ManagedSandbox` / :class:`ManagedSandboxSession` exactly as a
real provider is: it implements only the primitives of the kit's provider seam and a session
subclass, so the ledger, the claims, the verbs, the recovery and the session-create POLICY
CHOKEPOINT all run the SHIPPED kit. Each exec is a REAL host subprocess (no docker, no vendor SDK),
so a consumer's ``exec`` / ``exec_start`` / file transfer travels the genuine spawn + stream +
teardown path a container provider would.

Every directory lives under the provider's root (``SANDBOX_FAKE_ROOT``), which the workers of one
stack share as they share the ledger:

* a persistent key's disks are ``tai-sbx-<key>`` (the workspace) and ``tai-sbx-<key>.home``, made
  by the key's first create and kept until their removal;
* every session's compute, persistent or ephemeral, is a compute directory
  ``.compute/<key>.<suffix>``, the suffix minted per compute, holding the kit's host-process
  compute record with the spec's ``engine_hosts``, ``way_hosts`` and disk class as its provider fields, and the
  session's facts, its home and its environment's image among their fields, from which any worker
  builds the runtime session, and its ``private`` directory, where the kit writes the session's
  base-env file; an ephemeral session's workspace is a fresh directory made inside it and its home
  ``home`` inside it, both dying with the compute;
* a compute is held by a holder process of its own (``sandbox_compute_holder``), started as the
  kit starts a holder and kept once the record names it, so the compute and every process in it stand
  through the death of the worker that created it or ran an exec in it, until its end;
* a prepared environment is a directory of its own;
  a new home is made empty.

A host process mounts nothing, so the home is a directory of the host, which the kit gives every
exec as its ``HOME``. A host process is uncapped and unconfined, so the capabilities offer no cap
and no isolation but the one a setting claims (``sandbox_isolation``). A disk class is offered and
kept in the compute's record, never acted on: a host directory is one kind of disk. Each tier is
offered as a rule list, never enforced: the record of every session's compute holds the list the
kit's reach in force gives its tier, rewritten at every apply of a new reach, and a probe run in the
session walks it; its process stays on the host network.

An image's name may order a prepare, a create or a session's sleep to be refused or to fail, a
create to be held until the test releases it, or a session's read of one file to be held open, for a
time or until the test releases it, a read whose compute ended meanwhile failing. Every command runs
with the proxy the provider's own setting names, where it names one (``sandbox_proxy``).

REGISTERED at import via ``tai42_app.sandboxes.register_sandbox`` (the skeleton binds the
operator-resolved policy onto the instance), so a manifest activates it by naming this module in
the scalar ``sandbox_module`` slot.

SECURITY INVARIANTS: a subprocess is spawned with a CLEAN env,
the compute's own (a fixed ``PATH`` base and the compute's name, never the host ``os.environ``); the
session's env reaches an exec through the kit's channels alone; an exec's kill goes through the kit's
:class:`HostProcess`, which signals a group only while its own anchor holds it, and a compute's end
reaches the processes whose environment names that compute (``sandbox_compute_processes``), its holder
among them. A create's record writes and the apply of a reach hold the provider's one lock, the kit's
lock on the directory its computes lie in, so the apply never writes back a record the create changed.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    SANDBOX_DISKS,
    ExecResult,
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxDirEntry,
    SandboxDisk,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxExecHandle,
    SandboxIsolation,
    SandboxResourceReading,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import (
    ClaimRenewal,
    ComputeHolder,
    ComputeMarkers,
    ExecDeadline,
    HostExecHandle,
    HostProcess,
    ListedCompute,
    ListedEnvironment,
    MadeCompute,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxDiskGoneError,
    SandboxDispatchSettings,
    SandboxSettings,
    SessionFacts,
    StandingCompute,
    compute_directory_of,
    destroy_recorded_compute,
    hold_directory_lock,
    list_compute_directories,
    list_compute_directories_of_key,
    list_compute_objects,
    make_compute_directory,
    reach_in_force,
    read_session_facts,
    read_standing_computes,
    remove_compute_directory,
    remove_computes_left_on_key,
    run_host_process,
    start_holder,
    write_compute_record,
    write_session_facts,
)
from tai42_kit.sandbox.exec_channels import unwrap_exec, wrap_exec
from tai42_kit.sandbox.host_compute_record import RECORD_NAME
from tai42_kit.sandbox.host_files import (
    list_host_directory,
    pack_host_directory,
    read_host_file,
    stat_host_path,
    unpack_into_host_directory,
    write_host_file,
)
from tai42_kit.sandbox.ledger import LedgerClientFactory, SessionRow
from tai42_kit.sandbox.network import ReachPolicy
from tai42_kit.sandbox.session import PathEntry

from tai42_e2e_fixtures.sandbox_compute_holder import HOLDER_ARGV, KEEP, READY
from tai42_e2e_fixtures.sandbox_compute_processes import (
    COMPUTE_VARIABLE,
    end_compute_processes,
    end_fallen_processes,
)
from tai42_e2e_fixtures.sandbox_computes import compute_parent
from tai42_e2e_fixtures.sandbox_disks import (
    DISK_CLASS_FIELD,
    ROOT_SETTING,
    home_disk,
    make_dir,
    remove_tree,
    workspace_disk,
)
from tai42_e2e_fixtures.sandbox_environments import (
    make_prepared,
    prepared_cache_keys,
    prepared_dir,
    prepared_image,
    remove_prepared,
)
from tai42_e2e_fixtures.sandbox_isolation import with_claimed_isolation
from tai42_e2e_fixtures.sandbox_network import RULES_FIELD, rules_field, session_rules
from tai42_e2e_fixtures.sandbox_processes import ComputeProcesses
from tai42_e2e_fixtures.sandbox_proxy import CommandProxy, command_proxy_from_env
from tai42_e2e_fixtures.sandbox_runner import resolve_launch
from tai42_e2e_fixtures.sandbox_switches import (
    HELD_TRANSFER_SECONDS,
    check_create,
    check_prepare,
    check_sleep,
    count_create,
    create_hold,
    hold_until_released,
    holds_read,
    read_hold,
    sleep_hold,
)

# The compute's own PATH, so a spawned subprocess never inherits the host environment.
_BASE_PATH = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")

# The home of an ephemeral session, inside its compute directory.
_EPHEMERAL_HOME = "home"

# The compute's private directory, inside its compute directory.
_PRIVATE_DIR = "private"

# What the compute's holder is called in an error.
_HOLDER_NAME = "the fake compute's holder"

# Why the provider reports no cpu and no memory reading.
_UNCAPPED_REASON = "a host process is uncapped"

_CAPABILITIES = ProviderCapabilities(
    tiers=frozenset({"none", "internal", "egress"}),
    egress_allow_list=True,
    internal_cidrs=True,
    isolation=frozenset({"none"}),
    create_env=True,
    environment=SandboxEnvironmentCapability(form="directory", custom_image=True),
    disk_classes=True,
)


def _spawned_pid(pid: int) -> int:
    """The holder's pid: the holder is the process spawned."""
    return pid


def _root_from_env() -> str:
    root = os.environ.get(ROOT_SETTING)
    if not root:
        raise SandboxError(f"{ROOT_SETTING} is unset: the fake sandbox provider has no directory for its disks")
    return root


class FakeSandboxSession(ManagedSandboxSession):
    """One session's runtime I/O as host subprocesses over its workspace directory, built anew at every act.

    Its ``id`` is its compute directory. Paths of the file verbs and every ``cwd`` arrive absolute and resolved by the
    kit session, every link on them followed and contained in the workspace. Every process an exec spawns is held in
    the compute's ``processes`` until it ends or the compute does.
    """

    def __init__(
        self, *, sandbox: FakeSandbox, session_id: str, facts: SessionFacts, processes: ComputeProcesses
    ) -> None:
        super().__init__(sandbox=sandbox, session_id=session_id)
        self._provider = sandbox
        home_path, image = facts.fields.get("home_path"), facts.fields.get("image")
        if not isinstance(home_path, str) or not (image is None or isinstance(image, str)):
            raise SandboxError(
                f"the session facts of the compute {session_id} name no home, or an image that is no string"
            )
        self._facts = facts
        self._home_path = home_path
        self._image = image
        self._held = processes

    @property
    def workspace_path(self) -> str:
        return self._facts.workspace_path

    @property
    def home_path(self) -> str:
        return self._home_path

    @property
    def private_dir_path(self) -> str:
        return os.path.join(self.id, _PRIVATE_DIR)

    def command_lines(self) -> list[str]:
        """The command line of every process of the compute this worker started that is still running."""
        return self._held.command_lines()

    # -- exec -------------------------------------------------------------------------------

    async def _spawn(self, argv: Sequence[str], *, cwd: str, stdin: bool) -> HostProcess:
        """Spawn a subprocess in its own process group, anchored by the kit, and hold it.

        The command the kit's wrapper runs is launched as the runner seam resolves it, through ``env`` where the
        provider names a proxy, so the proxy's variables win over the session's own. A spawn failure (a missing
        binary, an unwritable cwd) raises a typed error NAMING the binary.
        """
        self._held.check_standing()
        wrapped = unwrap_exec(argv)
        command = list(argv) if wrapped is None else wrapped.argv
        launch = resolve_launch(command)
        proxy = self._provider.command_proxy
        if proxy is not None:
            launch = ["env", *(f"{name}={value}" for name, value in proxy.variables().items()), *launch]
        if wrapped is not None:
            launch = wrap_exec(launch, env_file=wrapped.env_file, block_length=wrapped.block_length)
        try:
            process = await HostProcess.spawn(
                launch, cwd=cwd, env={"PATH": _BASE_PATH, COMPUTE_VARIABLE: self.id}, stdin=stdin
            )
        except (OSError, ValueError) as exc:
            raise SandboxError(f"sandbox exec could not spawn {command[0]!r}: {exc}") from exc
        # The wrapper becomes its command, so the process list shows the command.
        await self._held.hold(process, command)
        return process

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        process = await self._spawn(argv, cwd=cwd, stdin=stdin is not None)
        try:
            return await run_host_process(
                process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=max_output_bytes
            )
        finally:
            self._held.drop(process)

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        deadline = None if timeout_seconds is None else ExecDeadline.from_now(timeout_seconds)
        process = await self._spawn(argv, cwd=cwd, stdin=True)
        handle = HostExecHandle(process, deadline=deadline)
        self._held.hold_handle(handle)
        return handle

    # -- files ------------------------------------------------------------------------------

    async def _stat(self, path: str) -> PathEntry | None:
        return stat_host_path(path)

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        await write_host_file(path, data)

    async def _get_file(self, path: str) -> bytes:
        hold = read_hold(self._image, path)
        if hold is not None:
            await hold_until_released(self._provider.root, hold)
        if holds_read(self._image, path):
            await asyncio.sleep(HELD_TRANSFER_SECONDS)  # noqa: TID251 - the transfer a test outlasts the idle limit with
        if (hold is not None or holds_read(self._image, path)) and not os.path.isdir(self.id):
            raise SandboxError(f"the compute {self.id} ended under the transfer of {path!r}")
        return await read_host_file(path)

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        return list_host_directory(path)

    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        await unpack_into_host_directory(path, tar_stream, root=self.workspace_path, host_path=lambda same: same)

    async def _get_directory(self, path: str) -> bytes:
        """The directory ``path`` as a tar stream of its members named from inside it, ``.`` and ``./…``."""
        return await pack_host_directory(path)


class FakeSandbox(ManagedSandbox):
    """Process-based fake provider registered into the scalar sandbox slot.

    It implements the seam's primitives over the directories of its root (the module's layout). ``root`` replaces
    ``SANDBOX_FAKE_ROOT``; ``ledger_client`` and ``settings`` replace the kit's pooled ledger client and
    ``TAI_SANDBOX_`` settings. Two instances on one root and one ledger are two workers over one hosting layer. A
    compute's end, by any worker, ends every process of it.
    """

    def __init__(
        self,
        *,
        root: str | None = None,
        ledger_client: LedgerClientFactory | None = None,
        settings: SandboxSettings | None = None,
    ) -> None:
        super().__init__(ledger_client=ledger_client, settings=settings)
        self._given_ledger_client = ledger_client
        self._given_settings = settings
        self._root = os.path.realpath(root if root is not None else _root_from_env())
        # Read once at construction (recycle re-imports this module and rebuilds the provider on
        # a settings flip).
        self._command_proxy = command_proxy_from_env()
        self._offered = with_claimed_isolation(_CAPABILITIES)
        # This worker's processes in each compute, by compute directory, until the compute ends here.
        self._processes: dict[Path, ComputeProcesses] = {}

    @property
    def command_proxy(self) -> CommandProxy | None:
        """The proxy every command runs with, ``None`` for none."""
        return self._command_proxy

    @property
    def root(self) -> str:
        """The directory every disk, compute and prepared environment lives under."""
        return self._root

    def peer(self) -> FakeSandbox:
        """A second worker over this provider's root and ledger settings."""
        return type(self)(root=self._root, ledger_client=self._given_ledger_client, settings=self._given_settings)

    def dispatch_settings(self) -> SandboxDispatchSettings:
        """The kit-declared dispatch defaults."""
        return SandboxDispatchSettings()

    async def capabilities(self) -> ProviderCapabilities:
        """The three tiers as rule lists, the allow-list, a session's env, and an environment as a directory."""
        return self._offered

    # -- the layout -------------------------------------------------------------------------

    def workspace_disk(self, workspace_key: str) -> str:
        """The persistent workspace disk of ``workspace_key``."""
        return workspace_disk(self._root, workspace_key)

    def home_disk(self, workspace_key: str) -> str:
        """The persistent home disk of ``workspace_key``."""
        return home_disk(self._root, workspace_key)

    def compute_dirs(self, workspace_key: str) -> list[str]:
        """The compute directories of ``workspace_key`` there now."""
        return [
            str(directory) for directory in list_compute_directories_of_key(compute_parent(self._root), workspace_key)
        ]

    def prepared_dir(self, cache_key: str) -> str:
        """The directory a prepared environment of ``cache_key`` is materialised in."""
        return prepared_dir(self._root, cache_key)

    # -- the durable disks ------------------------------------------------------------------

    def _disk_path(self, workspace_key: str, disk: SandboxDisk) -> str:
        """The persistent ``disk`` of ``workspace_key``."""
        return self.workspace_disk(workspace_key) if disk == "workspace" else self.home_disk(workspace_key)

    async def _ready_for_disks(self, spec: SandboxSessionSpec) -> None:
        # A create its switch ends leaves no disk of a first create behind.
        await self._meet_create_switch(spec)

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        return os.path.isdir(self._disk_path(workspace_key, disk))

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        make_dir(self._disk_path(workspace_key, disk))
        return True

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        remove_tree(self._disk_path(workspace_key, disk))

    # -- the compute ------------------------------------------------------------------------

    async def _meet_create_switch(self, spec: SandboxSessionSpec) -> str | None:
        """Hold or end a create as its environment's image orders; return that image, ``None`` with no environment."""
        if spec.prepared_environment is None:
            return None
        cache_key = spec.prepared_environment.cache_key
        image = prepared_image(self._root, cache_key)
        hold = create_hold(image, self.prepared_dir(cache_key))
        if hold is not None:
            await hold_until_released(self._root, hold)
        check_create(image, self.prepared_dir(cache_key))
        return image

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        image = await self._meet_create_switch(spec)
        key = row.workspace_key
        if spec.durability == "persistent":
            for disk in SANDBOX_DISKS:
                if not os.path.isdir(self._disk_path(key, disk)):
                    raise SandboxDiskGoneError(disk)
        await remove_computes_left_on_key(
            compute_parent(self._root), key, renew=renew, end_holder=self._end_held_compute
        )
        await self._end_fallen_processes()
        async with self._computes_lock():
            made = await make_compute_directory(
                compute_parent(self._root),
                ComputeMarkers.of_session(
                    workspace_key=key, row_id=row.id, spec=spec, way_hosts=tuple(way_host_addresses)
                ),
                end_holder=self._end_held_compute,
                fields={
                    "engine_hosts": list(spec.engine_hosts),
                    "way_hosts": list(spec.way_hosts),
                    DISK_CLASS_FIELD: spec.disk_class,
                    RULES_FIELD: rules_field(
                        session_rules(
                            spec.network, way_host_addresses, reach_in_force(), self.sandbox_settings().internal_cidrs
                        )
                    ),
                },
            )
            try:
                if made.scratch is None:
                    workspace, home = self.workspace_disk(key), self.home_disk(key)
                else:
                    workspace, home = str(made.scratch), str(made.directory / _EPHEMERAL_HOME)
                    make_dir(home)
                make_dir(str(made.directory / _PRIVATE_DIR))
                facts = SessionFacts(
                    workspace_path=os.path.realpath(workspace),
                    fields={"home_path": os.path.realpath(home), "image": image},
                )
                write_session_facts(made.directory, facts)
                if spec.prepared_environment is not None:
                    count_create(self.prepared_dir(spec.prepared_environment.cache_key))
                return (await self._hold(made)).provider_ref
            except BaseException as failed:
                try:
                    await remove_compute_directory(made.directory, end_holder=self._end_held_compute)
                except SandboxError as left:
                    failed.add_note(str(left))
                raise

    async def _hold(self, made: MadeCompute) -> MadeCompute:
        """Start the compute's holder, record it in the compute's record and keep it; one not recorded is killed."""
        started = await start_holder(
            HOLDER_ARGV,
            env={"PATH": _BASE_PATH, COMPUTE_VARIABLE: str(made.directory)},
            holder_pid=_spawned_pid,
            name=_HOLDER_NAME,
            ready_line=READY,
            keep_line=KEEP,
        )
        try:
            record = await write_compute_record(
                made.directory,
                markers=made.record.markers,
                holder=ComputeHolder.of_process(started.pid),
                fields=made.record.fields,
            )
        except BaseException as failed:
            try:
                await started.kill()
            except SandboxError as left:
                failed.add_note(str(left))
            raise
        started.keep()
        return dataclasses.replace(made, record=record)

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        """Rewrite every standing session compute's rule list under ``reach``, its own way hosts' addresses kept.

        Every record is read before any is written, under the provider's one lock, which a create holds
        from its read of the reach to its last record write; a compute gone before its write takes nothing
        and is not returned, its session no longer running.
        """
        async with self._computes_lock():
            standing = await read_standing_computes(
                list_compute_directories(compute_parent(self._root)), end_holder=self._end_held_compute
            )
            await self._end_fallen_processes()
            computes = [
                (compute, compute.record.markers)
                for compute in standing
                if compute.removal_failure is None and isinstance(compute.record.markers, ComputeMarkers)
            ]
            internal_cidrs = self.sandbox_settings().internal_cidrs
            for compute, markers in computes:
                rules = session_rules(markers.network, markers.way_hosts, reach, internal_cidrs)
                try:
                    await write_compute_record(
                        compute.directory,
                        markers=markers,
                        holder=compute.record.holder,
                        fields={**compute.record.fields, RULES_FIELD: rules_field(rules)},
                    )
                except SandboxError:
                    # The compute was removed after the read: its session runs no more.
                    if compute.directory.exists():
                        raise
        return []

    @asynccontextmanager
    async def _computes_lock(self) -> AsyncIterator[None]:
        """Hold the provider's one lock, over every worker of the root: the kit's lock on the computes' directory."""
        parent = compute_parent(self._root)
        make_dir(str(parent))
        async with hold_directory_lock(parent) as parent_fd:
            if parent_fd is None:
                raise SandboxError(f"the directory of the computes {parent} is gone: its lock cannot be taken")
            yield

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> FakeSandboxSession:
        directory = compute_directory_of(provider_ref)
        facts = read_session_facts(directory)
        return FakeSandboxSession(
            sandbox=self,
            session_id=str(directory),
            facts=facts,
            processes=self._processes.setdefault(directory, ComputeProcesses(str(directory))),
        )

    async def _describe_compute(
        self, provider_ref: ProviderRef
    ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        return SandboxResourceReading(reason=_UNCAPPED_REASON), SandboxResourceReading(reason=_UNCAPPED_REASON)

    async def sleep_session(self, session_id: str) -> None:
        """Sleep the session, or end or hold its sleep as its environment's image orders.

        The order is read here: the primitive that ends a compute serves a sleep and a destroy alike. A held sleep
        waits after the base sleep wrote the row ``asleep``, so a reader of the row sees the compute down while the
        sleep has not returned.
        """
        row = await self.session_ledger.read_row(session_id)
        image: str | None = None
        if row is not None and row.state == "running" and row.cache_key is not None:
            image = prepared_image(self._root, row.cache_key)
            check_sleep(image, self.prepared_dir(row.cache_key))
        await super().sleep_session(session_id)
        hold = sleep_hold(image)
        if hold is not None:
            await hold_until_released(self._root, hold)

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        # A compute another worker already removed may still have processes to end.
        await self._end_processes(compute_directory_of(provider_ref))
        return await destroy_recorded_compute(provider_ref, end_holder=self._end_held_compute)

    async def _end_held_compute(self, compute: StandingCompute) -> None:
        """The end of a held compute: every process in it."""
        await self._end_processes(compute.directory)

    async def _end_processes(self, directory: Path) -> None:
        """End every process in the compute ``directory``; a kill that fails leaves this worker's held here."""
        processes = self._processes.get(directory)
        if processes is not None:
            await processes.end()
            self._processes.pop(directory, None)
        await end_compute_processes(directory)

    async def _end_fallen_processes(self) -> None:
        """End the processes of every compute gone from the computes' directory.

        The kit removes a compute that fell with its holder without its end, and its processes outlive the holder.
        """
        await end_fallen_processes(compute_parent(self._root).resolve())

    # -- the listing ------------------------------------------------------------------------

    async def _list_objects(self) -> list[ProviderObject]:
        """The computes the kit's records list and every environment's directory.

        The processes of a compute that is gone, or dead and not removed, are ended.
        """
        # Read first: a compute that comes up during the listing is not one that is gone.
        held = list(self._processes)
        computes = await list_compute_objects(compute_parent(self._root), end_holder=self._end_held_compute)
        standing = {
            compute_directory_of(obj.provider_ref)
            for obj in computes
            if isinstance(obj, ListedCompute) and obj.removal_failure is None
        }
        for directory in held:
            if directory not in standing:
                await self._end_processes(directory)
        await self._end_fallen_processes()
        return [*computes, *(ListedEnvironment(cache_key=key) for key in prepared_cache_keys(self._root))]

    async def describe(self, row: SessionRow) -> str:
        """The host's account of the compute ``row`` records: its record, its files and its processes' command lines.

        Raises :class:`SandboxError` where the host shows no such compute.
        """
        if row.provider_ref is None:
            raise SandboxError(f"the row {row.id} records no compute")
        directory = compute_directory_of(row.provider_ref)
        try:
            record = (directory / RECORD_NAME).read_text(encoding="utf-8")
        except OSError as exc:
            raise SandboxError(f"the host shows no compute for the row {row.id}: {exc}") from exc
        places = [directory, Path(self.workspace_disk(row.workspace_key)), Path(self.home_disk(row.workspace_key))]
        files = [str(path) for place in places if place.is_dir() for path in [place, *sorted(place.rglob("*"))]]
        processes = self._processes.get(directory)
        return "\n".join([record, *files, *([] if processes is None else processes.command_lines())])

    # -- prepared environments --------------------------------------------------------------

    async def _prepare_environment(
        self, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal, *, isolation: SandboxIsolation
    ) -> ReadyEnvironment:
        check_prepare(definition.image)
        return make_prepared(self._root, definition, cache_key)

    async def _environment_stands(self, cache_key: str, environment: ReadyEnvironment) -> bool:
        return cache_key in prepared_cache_keys(self._root)

    async def _remove_environment(self, cache_key: str) -> None:
        remove_prepared(self._root, cache_key)


# Plain call (not a decorator) so ``FakeSandbox`` keeps its concrete class type; the skeleton
# registry instantiates it and binds the operator-resolved policy onto the instance.
tai42_app.sandboxes.register_sandbox(FakeSandbox)
