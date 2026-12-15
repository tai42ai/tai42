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
  compute record with the creating worker's process as the holder and the spec's ``engine_hosts`` and
  ``way_hosts`` as its provider fields, and the session's facts
  (:mod:`~tai42_kit.sandbox.host_session_facts`), its home and its environment's image among their
  fields, from which any worker builds the runtime session; an ephemeral session's workspace is a
  fresh directory made inside it and its home ``home`` inside it, both dying with the compute;
* a prepared environment is a directory of its own (:mod:`~tai42_e2e_fixtures.sandbox_environments`),
  whose home seeds a new home.

A host process mounts nothing, so the home reaches an exec as its ``HOME``, the home's directory on
the host. A host process is uncapped and unconfined, so the capabilities offer no cap, no isolation
and no ``internal`` tier; a ``none`` spec is taken, its process left on the host network (a tier the
e2e sets open sessions on, never confined). An image's name may order a prepare, a create or a
session's sleep to be refused or to fail, a create to be held until the test releases it, or a
session's read of one file to be held open, for a time or until the test releases it, a read whose
compute ended meanwhile failing (``sandbox_switches``).

REGISTERED at import via ``tai42_app.sandboxes.register_sandbox`` (the skeleton binds the
operator-resolved policy onto the instance), so a manifest activates it by naming this module in
the scalar ``sandbox_module`` slot.

SECURITY INVARIANTS (mirroring the real host provider): a subprocess is spawned with a CLEAN env
(a fixed ``PATH`` base, the home, the session's ``spec.env`` and any per-exec overlay, never the
host ``os.environ``); a ``SecretStr`` value is unwrapped ONLY at the spawn call and in the session's
facts; every kill goes through the kit's :class:`HostProcess`, which signals a group only while its
own anchor holds it.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import tarfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentRef,
    ProviderCapabilities,
    SandboxDirEntry,
    SandboxDirEntryKind,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxExecHandle,
    SandboxFileNotFoundError,
    SandboxResourceReading,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import (
    ClaimRenewal,
    ComputeMarkers,
    ExecDeadline,
    HostExecHandle,
    HostProcess,
    ListedCompute,
    ListedEnvironment,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    SandboxDiskGoneError,
    SandboxDispatchSettings,
    SandboxSettings,
    SessionFacts,
    StandingCompute,
    compute_directory_of,
    destroy_recorded_compute,
    list_compute_objects,
    make_compute_directory,
    read_session_facts,
    remove_compute_directory,
    run_host_process,
    write_session_facts,
)
from tai42_kit.sandbox.host_compute_record import RECORD_NAME
from tai42_kit.sandbox.host_files import read_host_file, stat_host_path, write_host_file
from tai42_kit.sandbox.ledger import LedgerClientFactory, SessionRow
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.session_marker import marker_refusing_filter

from tai42_e2e_fixtures.sandbox_computes import compute_directories, compute_parent
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, home_disk, make_dir, remove_tree, workspace_disk
from tai42_e2e_fixtures.sandbox_environments import (
    make_home,
    make_prepared,
    prepared_cache_keys,
    prepared_dir,
    prepared_image,
    remove_prepared,
)
from tai42_e2e_fixtures.sandbox_processes import ComputeProcesses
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
)

logger = logging.getLogger(__name__)

# A fixed PATH base so a spawned subprocess never inherits the host environment; the home, the
# session's ``spec.env`` and any per-exec overlay are layered on top of it.
_BASE_PATH = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")

# The home of an ephemeral session, inside its compute directory.
_EPHEMERAL_HOME = "home"

# Why the provider reports no cpu and no memory reading.
_UNCAPPED_REASON = "a host process is uncapped"

_CAPABILITIES = ProviderCapabilities(
    tiers=frozenset({"none", "egress"}),
    isolation=frozenset({"none"}),
    create_env=True,
    environment=SandboxEnvironmentCapability(form="directory"),
)


def _root_from_env() -> str:
    root = os.environ.get(ROOT_SETTING)
    if not root:
        raise SandboxError(f"{ROOT_SETTING} is unset: the fake sandbox provider has no directory for its disks")
    return root


def _entry_kind(entry: os.DirEntry[str]) -> SandboxDirEntryKind:
    if entry.is_symlink():
        return "symlink"
    if entry.is_dir():
        return "directory"
    if entry.is_file():
        return "file"
    return "other"


def _unpack_tar(tar_stream: bytes, path: str, *, root: str) -> None:
    refuse = marker_refusing_filter(root)
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
            for member in archive.getmembers():
                refuse(member, path)
            make_dir(path)
            archive.extractall(path, filter=refuse)  # noqa: S202 — the kit's filter is tarfile's data filter and more
    except (tarfile.TarError, OSError) as exc:
        raise SandboxError(f"sandbox put_file(directory=True) failed for {path!r}: {exc}") from exc


def _pack_tar(path: str) -> bytes:
    buffer = io.BytesIO()
    try:
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            archive.add(path, arcname=".")
    except OSError as exc:
        raise SandboxError(f"sandbox get_file(directory=True) failed for {path!r}: {exc}") from exc
    return buffer.getvalue()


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

    def command_lines(self) -> list[str]:
        """The command line of every process of the compute this worker started that is still running."""
        return self._held.command_lines()

    # -- env --------------------------------------------------------------------------------

    def _build_env(self, env: dict[str, SecretStr] | None, extra: dict[str, str]) -> dict[str, str]:
        """The CLEAN subprocess env: ``PATH``, the home as ``HOME``, ``spec.env``, the per-exec
        ``env`` (per-exec keys win) and the runner seam's ``extra``. ``SecretStr`` values are
        unwrapped ONLY here, never logged."""
        merged: dict[str, str] = {"PATH": _BASE_PATH, "HOME": self._home_path}
        for key, value in self._facts.env.items():
            merged[key] = value.get_secret_value()
        for key, value in (env or {}).items():
            merged[key] = value.get_secret_value()
        merged.update(extra)
        return merged

    async def _spawn(
        self, argv: Sequence[str], *, cwd: str, env: dict[str, SecretStr] | None, stdin: bool
    ) -> HostProcess:
        """Spawn a subprocess in its own process group, anchored by the kit, and hold it.

        A spawn failure (a missing binary, an unwritable cwd, an env the host cannot hold)
        raises a typed error NAMING the binary, never any env value.
        """
        self._held.check_standing()
        launch, extra = resolve_launch(argv)
        if not launch:
            raise SandboxError("sandbox exec requires a non-empty argv")
        child_env = self._build_env(env, extra)
        try:
            process = await HostProcess.spawn(launch, cwd=cwd, env=child_env, stdin=stdin)
        except (OSError, ValueError) as exc:
            raise SandboxError(f"sandbox exec could not spawn {launch[0]!r}: {exc}") from exc
        await self._held.hold(process, argv)
        return process

    # -- exec -------------------------------------------------------------------------------

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        process = await self._spawn(argv, cwd=cwd, env=env, stdin=stdin is not None)
        try:
            return await run_host_process(
                process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
            )
        finally:
            self._held.drop(process)

    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        deadline = ExecDeadline.from_now(timeout_seconds)
        process = await self._spawn(argv, cwd=cwd, env=env, stdin=True)
        handle = HostExecHandle(process, deadline=deadline)
        self._held.hold_handle(handle)
        return handle

    # -- files ------------------------------------------------------------------------------

    async def stat_path(self, path: str) -> PathEntry | None:
        return stat_host_path(path)

    async def put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        await write_host_file(path, data)

    async def get_file(self, path: str) -> bytes:
        hold = read_hold(self._image, path)
        if hold is not None:
            await hold_until_released(self._provider.root, hold)
        if holds_read(self._image, path):
            await asyncio.sleep(HELD_TRANSFER_SECONDS)  # noqa: TID251 — the transfer held open under test
        if (hold is not None or holds_read(self._image, path)) and not os.path.isdir(self.id):
            raise SandboxError(f"the compute {self.id} ended under the transfer of {path!r}")
        return await read_host_file(path)

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        try:
            with os.scandir(path) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
                listed = [
                    SandboxDirEntry(
                        name=entry.name,
                        kind=_entry_kind(entry),
                        bytes=entry.stat(follow_symlinks=False).st_size if entry.is_file() else 0,
                        modified_at=datetime.fromtimestamp(entry.stat(follow_symlinks=False).st_mtime, tz=UTC),
                    )
                    for entry in entries
                ]
        except FileNotFoundError as exc:
            raise SandboxFileNotFoundError(path) from exc
        except OSError as exc:
            raise SandboxError(f"sandbox list_dir failed for {path!r}: {exc}") from exc
        return listed

    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        """Unpack ``tar_stream`` into ``path``, its entries landing through the kit's marker-refusing filter.

        An entry the ``data`` filter refuses (one that would land outside ``path``, a device, a link out
        of it) or that lands at the platform's marker fails the put: refused before anything lands where
        the workspace as it stands shows it, as it is reached where a link an earlier entry made does.
        """
        await asyncio.to_thread(_unpack_tar, tar_stream, path, root=self.workspace_path)

    async def get_directory(self, path: str) -> bytes:
        """The directory ``path`` as a tar stream rooted at its content."""
        return await asyncio.to_thread(_pack_tar, path)


class FakeSandbox(ManagedSandbox):
    """Process-based fake provider registered into the scalar sandbox slot.

    It implements the seam's primitives over the directories of its root (the module's layout). ``root`` replaces
    ``SANDBOX_FAKE_ROOT``; ``ledger_client`` and ``settings`` replace the kit's pooled ledger client and
    ``TAI_SANDBOX_`` settings. Two instances on one root and one ledger are two workers over one hosting layer. The
    processes a worker's execs run are that worker's: it ends them, and no other worker reaches them, so a compute
    another worker ended leaves them running until this worker's next listing.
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
        # This worker's processes in each compute, by compute directory, until the compute ends here.
        self._processes: dict[Path, ComputeProcesses] = {}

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
        """The two tiers a host process runs under unconfined, a session's env, and an environment as a directory."""
        return _CAPABILITIES

    # -- the layout -------------------------------------------------------------------------

    def workspace_disk(self, workspace_key: str) -> str:
        """The persistent workspace disk of ``workspace_key``."""
        return workspace_disk(self._root, workspace_key)

    def home_disk(self, workspace_key: str) -> str:
        """The persistent home disk of ``workspace_key``."""
        return home_disk(self._root, workspace_key)

    def compute_dirs(self, workspace_key: str) -> list[str]:
        """The compute directories of ``workspace_key`` there now."""
        return [str(directory) for directory in compute_directories(self._root, workspace_key)]

    def prepared_dir(self, cache_key: str) -> str:
        """The directory a prepared environment of ``cache_key`` is materialised in."""
        return prepared_dir(self._root, cache_key)

    # -- the durable disks ------------------------------------------------------------------

    async def _ensure_disks(self, workspace_key: str, spec: SandboxSessionSpec) -> None:
        # A create its switch ends leaves no disk of a first create behind.
        await self._meet_create_switch(spec)
        workspace, home = self.workspace_disk(workspace_key), self.home_disk(workspace_key)
        missing = [disk for disk in (workspace, home) if not os.path.isdir(disk)]
        try:
            make_dir(workspace)
            make_home(self._root, home, spec.prepared_environment)
        except Exception as failed:
            for disk in missing:
                try:
                    remove_tree(disk)
                except SandboxError as left:
                    failed.add_note(str(left))
            raise

    async def _remove_disks(self, workspace_key: str) -> None:
        remove_tree(self.workspace_disk(workspace_key))
        remove_tree(self.home_disk(workspace_key))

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
        self, row: SessionRow, spec: SandboxSessionSpec, way_host_addresses: Sequence[str], renew: ClaimRenewal
    ) -> ProviderRef:
        image = await self._meet_create_switch(spec)
        key = row.workspace_key
        if spec.durability == "persistent":
            if not os.path.isdir(self.workspace_disk(key)):
                raise SandboxDiskGoneError("workspace")
            if not os.path.isdir(self.home_disk(key)):
                raise SandboxDiskGoneError("home")
        await self._remove_leftovers(key, renew)
        made = await make_compute_directory(
            compute_parent(self._root),
            ComputeMarkers.of_session(workspace_key=key, row_id=row.id, spec=spec, way_hosts=tuple(way_host_addresses)),
            end_holder=self._end_held_compute,
            fields={"engine_hosts": list(spec.engine_hosts), "way_hosts": list(spec.way_hosts)},
        )
        try:
            if made.scratch is None:
                workspace, home = self.workspace_disk(key), self.home_disk(key)
            else:
                workspace, home = str(made.scratch), str(made.directory / _EPHEMERAL_HOME)
                make_home(self._root, home, spec.prepared_environment)
            facts = SessionFacts(
                workspace_path=os.path.realpath(workspace),
                env=dict(spec.env),
                fields={"home_path": os.path.realpath(home), "image": image},
            )
            write_session_facts(made.directory, facts)
            if spec.prepared_environment is not None:
                count_create(self.prepared_dir(spec.prepared_environment.cache_key))
        except Exception as failed:
            try:
                await remove_compute_directory(made.directory, end_holder=self._end_held_compute)
            except SandboxError as left:
                failed.add_note(str(left))
            raise
        return made.provider_ref

    async def _remove_leftovers(self, workspace_key: str, renew: ClaimRenewal) -> None:
        """Remove every compute standing on ``workspace_key``: what a creator that stopped left behind.

        The caller's claim is renewed first, so a creator whose claim lapsed removes nothing.
        """
        leftovers = compute_directories(self._root, workspace_key)
        if leftovers:
            await renew()
        for directory in leftovers:
            if await remove_compute_directory(directory, end_holder=self._end_held_compute):
                logger.warning("removed the compute %s left on workspace %s", directory, workspace_key)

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
        """Sleep the session, or end its sleep as its environment's image orders.

        The order is read here: the primitive that ends a compute serves a sleep and a destroy alike.
        """
        row = await self.session_ledger.read_row(session_id)
        if row is not None and row.state == "running" and row.cache_key is not None:
            check_sleep(prepared_image(self._root, row.cache_key), self.prepared_dir(row.cache_key))
        await super().sleep_session(session_id)

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        # A compute another worker already removed still has this worker's processes to end.
        await self._end_processes(compute_directory_of(provider_ref))
        return await destroy_recorded_compute(provider_ref, end_holder=self._end_held_compute)

    async def _end_held_compute(self, compute: StandingCompute) -> None:
        """The end of a held compute this worker can make: its own processes in it."""
        await self._end_processes(compute.directory)

    async def _end_processes(self, directory: Path) -> None:
        """End this worker's processes in the compute ``directory``; a kill that fails leaves them held here."""
        processes = self._processes.get(directory)
        if processes is None:
            return
        await processes.end()
        self._processes.pop(directory, None)

    # -- the listing ------------------------------------------------------------------------

    async def _list_objects(self) -> list[ProviderObject]:
        """The computes that stand, as the kit's records read, and every environment's directory.

        This worker's processes in a compute that is gone are ended.
        """
        # Read first: a compute that comes up during the listing is not one that is gone.
        held = list(self._processes)
        computes = await list_compute_objects(compute_parent(self._root), end_holder=self._end_held_compute)
        standing = {compute_directory_of(obj.provider_ref) for obj in computes if isinstance(obj, ListedCompute)}
        for directory in held:
            if directory not in standing:
                await self._end_processes(directory)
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
        self, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal
    ) -> PreparedEnvironmentRef:
        check_prepare(definition.image)
        return make_prepared(self._root, definition, cache_key)

    async def _remove_environment(self, cache_key: str) -> None:
        remove_prepared(self._root, cache_key)


# Plain call (not a decorator) so ``FakeSandbox`` keeps its concrete class type; the skeleton
# registry instantiates it and binds the operator-resolved policy onto the instance.
tai42_app.sandboxes.register_sandbox(FakeSandbox)
