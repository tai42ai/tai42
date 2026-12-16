"""A process-based FAKE sandbox provider the deterministic e2e sandbox suites ride.

Built on :class:`~tai42_kit.sandbox.ManagedSandbox` / :class:`ManagedSandboxSession` exactly as a
real provider is: it implements only the provider primitives and a session subclass, so the
ledger, the claims, the verbs, the recovery and the session-create POLICY CHOKEPOINT all run the
SHIPPED kit, and the importable kit conformance suite green-lights it unchanged. Each exec is a
REAL host subprocess (no docker, no vendor SDK), so a consumer's ``exec`` / ``exec_start`` / file
transfer travels the genuine spawn + stream + teardown path a container provider would.

Every directory lives under the provider's root (``SANDBOX_FAKE_ROOT``), which the workers of one
stack share as they share the ledger:

* a persistent key's disks are ``tai-sbx-<key>`` (the workspace) and, where the spec names a
  ``home_path``, ``tai-sbx-<key>.home`` — kept across sleep and reap until ``remove_workspace``
  or a destroy that removes the workspace;
* every session's compute, persistent or ephemeral, is a compute directory
  ``.compute/<key>.<suffix>``, the suffix minted per compute, holding the kit's host-process
  compute record with this worker's process as the holder and the spec's ``engine_hosts`` and
  ``way_hosts`` as its provider fields; an ephemeral session's workspace is a
  fresh directory made inside it and its home (where the spec names a ``home_path``) ``home``
  inside it, all dying with the compute; the listing is the kit's reading of those records, never
  a kept disk;
* a prepared environment is ``.prepared/<cache key>``, whose ``home`` seeds a new home disk.

A host process mounts nothing, so the home disk reaches an exec as its ``HOME``. A host process is
uncapped and unconfined: a cpu/memory cap and the ``internal`` tier are refused at create; a ``none``
spec is taken, its process left on the host network (a session's tier the e2e sets open on, never
confined), and the provider declares no tier. An image's name may order a prepare, a create, a session's sleep
to be refused or to fail, a create to find its workspace lost or to be held until the test releases it, or a session's
read of one file to be held open, for a time or until the test releases it, a read whose compute ended meanwhile failing
(``sandbox_switches``). An exec whose argv ``SANDBOX_FAKE_EXEC_ROUTES`` routes runs the script named there in the
argv's place (``sandbox_runner``). Every command runs with the proxy the provider's own setting names, where it
names one (``sandbox_proxy``).

REGISTERED at import via ``tai42_app.sandboxes.register_sandbox`` (the skeleton binds the
operator-resolved policy onto the instance), so a manifest activates it by naming this module in
the scalar ``sandbox_module`` slot.

SECURITY INVARIANTS (mirroring the real host provider): a subprocess is spawned with a CLEAN env
(a fixed ``PATH`` base, the home, the session's ``spec.env`` and any per-exec overlay, never the
host ``os.environ``); a ``SecretStr`` value is unwrapped ONLY at the spawn call; an exec's kill goes
through the kit's :class:`HostProcess`, which signals a group only while its own anchor holds it, and a
compute's end reaches the processes whose environment names that compute (``sandbox_compute_processes``).
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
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
    SandboxDirEntry,
    SandboxDirEntryKind,
    SandboxDurability,
    SandboxError,
    SandboxExecHandle,
    SandboxFileNotFoundError,
    SandboxResourceReading,
    SandboxSession,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    ExecDeadline,
    HostExecHandle,
    HostProcess,
    LabelledObject,
    ManagedSandbox,
    ManagedSandboxSession,
    SandboxDispatchSettings,
    SandboxSettings,
    StandingCompute,
    destroy_compute_object,
    list_compute_objects,
    make_compute_directory,
    remove_compute_directory,
    run_host_process,
)
from tai42_kit.sandbox.host_files import read_host_file, stat_host_path, write_host_file
from tai42_kit.sandbox.ledger import LedgerClientFactory, SessionRow
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.session_marker import marker_refusing_filter

from tai42_e2e_fixtures.sandbox_compute_processes import (
    COMPUTE_VARIABLE,
    end_compute_processes,
    end_fallen_processes,
)
from tai42_e2e_fixtures.sandbox_computes import compute_directories, compute_parent
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, home_disk, workspace_disk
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
)

# A fixed PATH base so a spawned subprocess never inherits the host environment; the home, the
# session's ``spec.env`` and any per-exec overlay are layered on top of it.
_BASE_PATH = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")

# When truthy the provider is single-tier: a ``persistent`` request is REJECTED loudly, so a
# suite can drive the spec-reject / policy-refusal persistent path against a provider that
# genuinely cannot honor durability.
_EPHEMERAL_ONLY_ENV = "SANDBOX_FAKE_EPHEMERAL_ONLY"

# The prepared environments' control subdirectory under the root; the workspace-key charset
# forbids a leading dot, so no disk is ever named like it.
_PREPARED_SUBDIR = ".prepared"

# What a prepared environment's directory holds: its definition, and the home a new home disk is
# seeded from, which names the environment it came from.
_PREPARED_DEFINITION = "definition.json"
_PREPARED_HOME = "home"
_PREPARED_HOME_MARK = ".prepared-environment"

# Why the provider reports no cpu and no memory reading.
_UNCAPPED_REASON = "a host process is uncapped"


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def _root_from_env() -> str:
    root = os.environ.get(ROOT_SETTING)
    if not root:
        raise SandboxError(f"{ROOT_SETTING} is unset: the fake sandbox provider has no directory for its disks")
    return root


def _remove_tree(path: str) -> None:
    """Remove a directory tree; a missing one is the idempotent no-op, any other failure raises typed."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SandboxError(f"sandbox teardown failed to remove {path!r}: {exc}") from exc


def _make_dir(path: str) -> None:
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise SandboxError(f"sandbox could not make the directory {path!r}: {exc}") from exc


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
            _make_dir(path)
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
    """One session's runtime I/O as host subprocesses over its workspace directory.

    Its ``id`` is its compute directory: its record, and an ephemeral session's workspace and home.

    Paths of the file verbs and every ``cwd`` arrive absolute and resolved by the kit session, every link on
    them followed and contained in the workspace. Every process an exec spawns is held until it ends or the
    session's processes are ended.
    """

    def __init__(
        self,
        *,
        sandbox: FakeSandbox,
        session_id: str,
        workspace_key: str,
        durability: SandboxDurability,
        workspace_path: str,
        home_dir: str | None,
        spec_env: dict[str, SecretStr],
        image: str | None,
    ) -> None:
        super().__init__(sandbox=sandbox, session_id=session_id)
        self._provider = sandbox
        self._image = image
        self._workspace_key = workspace_key
        self._durability: SandboxDurability = durability
        self._workspace_path = workspace_path
        self._home_dir = home_dir
        self._spec_env = dict(spec_env)
        self._handles: list[HostExecHandle] = []
        # Each process an exec spawned that may still run, with its command line.
        self._processes: dict[HostProcess, str] = {}

    @property
    def workspace_path(self) -> str:
        return self._workspace_path

    @property
    def workspace_key(self) -> str:
        """The workspace key the session's disks and object are named from."""
        return self._workspace_key

    @property
    def durability(self) -> SandboxDurability:
        """The session's durability tier, as its spec named it."""
        return self._durability

    @property
    def image(self) -> str | None:
        """The image of the environment the session was created over, ``None`` for none."""
        return self._image

    def command_lines(self) -> list[str]:
        """The command line of every process of the session still running."""
        return [line for process, line in self._processes.items() if process.running]

    # -- env --------------------------------------------------------------------------------

    def _build_env(self, env: dict[str, SecretStr] | None) -> dict[str, str]:
        """The CLEAN subprocess env: ``PATH``, the home disk as ``HOME``, ``spec.env``, the per-exec
        ``env`` (per-exec keys win) and, over them all, the provider's proxy variables and the compute the process
        belongs to. ``SecretStr`` values are unwrapped ONLY here, never logged."""
        merged: dict[str, str] = {"PATH": _BASE_PATH}
        if self._home_dir is not None:
            merged["HOME"] = self._home_dir
        for key, value in self._spec_env.items():
            merged[key] = value.get_secret_value()
        for key, value in (env or {}).items():
            merged[key] = value.get_secret_value()
        if self._provider.command_proxy is not None:
            merged.update(self._provider.command_proxy.variables())
        merged[COMPUTE_VARIABLE] = self.id
        return merged

    async def _spawn(
        self, argv: Sequence[str], *, cwd: str, env: dict[str, SecretStr] | None, stdin: bool
    ) -> HostProcess:
        """Spawn a subprocess in its own process group, anchored by the kit, and hold it.

        A spawn failure (a missing binary, an unwritable cwd, an env the host cannot hold)
        raises a typed error NAMING the binary, never any env value.
        """
        launch = resolve_launch(argv)
        if not launch:
            raise SandboxError("sandbox exec requires a non-empty argv")
        child_env = self._build_env(env)
        try:
            process = await HostProcess.spawn(launch, cwd=cwd, env=child_env, stdin=stdin)
        except (OSError, ValueError) as exc:
            raise SandboxError(f"sandbox exec could not spawn {launch[0]!r}: {exc}") from exc
        self._processes = {held: line for held, line in self._processes.items() if held.running}
        self._processes[process] = " ".join(argv)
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
            self._processes.pop(process, None)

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
        self._handles.append(handle)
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
        await asyncio.to_thread(_unpack_tar, tar_stream, path, root=self._workspace_path)

    async def get_directory(self, path: str) -> bytes:
        """The directory ``path`` as a tar stream rooted at its content."""
        return await asyncio.to_thread(_pack_tar, path)

    # -- teardown ---------------------------------------------------------------------------

    async def end_processes(self) -> None:
        """Kill every process the session's execs started, and whatever each left, in its process group or out of it.

        Idempotent on a process already ended.
        """
        handles, self._handles = self._handles, []
        processes, self._processes = self._processes, {}
        for handle in handles:
            await handle.kill()
        for process in processes:
            await process.kill()
        await end_compute_processes(Path(self.id))


class FakeSandbox(ManagedSandbox):
    """Process-based fake provider registered into the scalar sandbox slot.

    It meets every verb over the directories of its root (the module's layout). ``root`` replaces
    ``SANDBOX_FAKE_ROOT``; ``ledger_client`` and ``settings`` replace the kit's pooled ledger client
    and ``TAI_SANDBOX_`` settings. Two instances on one root and one ledger are two workers over
    one hosting layer. A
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
        self._ephemeral_only = _truthy(os.environ.get(_EPHEMERAL_ONLY_ENV))
        self._command_proxy = command_proxy_from_env()
        # This worker's runtime session on each key it runs one on.
        self._runtimes: dict[str, FakeSandboxSession] = {}

    @property
    def command_proxy(self) -> CommandProxy | None:
        """The proxy every command runs with, ``None`` for none."""
        return self._command_proxy

    @property
    def root(self) -> str:
        """The directory every disk, object and prepared environment lives under."""
        return self._root

    def peer(self) -> FakeSandbox:
        """A second worker over this provider's root and ledger settings."""
        return type(self)(root=self._root, ledger_client=self._given_ledger_client, settings=self._given_settings)

    def dispatch_settings(self) -> SandboxDispatchSettings:
        """The kit-declared dispatch defaults."""
        return SandboxDispatchSettings()

    @property
    def mounts_home_disk(self) -> bool:
        """A spec naming a ``home_path`` gets its home disk."""
        return True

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

    def _compute_parent(self) -> Path:
        """The control directory the compute directories lie in."""
        return compute_parent(self._root)

    def prepared_dir(self, cache_key: str) -> str:
        """The directory a prepared environment of ``cache_key`` is materialised in."""
        return os.path.join(self._root, _PREPARED_SUBDIR, cache_key.replace(":", "-"))

    # -- create -----------------------------------------------------------------------------

    def _reject_unenforceable(self, spec: SandboxSessionSpec) -> None:
        """REJECT loudly every spec facet a host process cannot honor; never a silent downgrade."""
        if spec.network == "internal":
            raise SandboxSpecRejectedError(
                f"provider cannot enforce: network {spec.network!r} — the process-based fake runs on the "
                "host network and cannot confine a host process to internal"
            )
        if spec.cpu is not None or spec.memory_mb is not None:
            raise SandboxSpecRejectedError(
                "provider cannot enforce: a cpu/memory_mb cap — the process-based fake has no "
                "cgroup/rlimit machinery and never runs a capped request uncapped"
            )
        if self._ephemeral_only and spec.durability == "persistent":
            raise SandboxSpecRejectedError(
                "provider cannot enforce: a persistent workspace — this fake is env-configured "
                f"single-tier ({_EPHEMERAL_ONLY_ENV}) and never downgrades a durable request to scratch"
            )

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        self._reject_unenforceable(spec)
        prepared = spec.prepared_environment
        image = None if prepared is None else self._prepared_image(prepared.cache_key)
        if prepared is not None:
            hold = create_hold(image, self.prepared_dir(prepared.cache_key))
            if hold is not None:
                await hold_until_released(self._root, hold)
            check_create(image, self.prepared_dir(prepared.cache_key))
        key = str(spec.workspace_key)
        if spec.durability == "persistent":
            _make_dir(self.workspace_disk(key))
        made = await make_compute_directory(
            self._compute_parent(),
            spec,
            end_holder=self._end_held_compute,
            fields={"engine_hosts": list(spec.engine_hosts), "way_hosts": list(spec.way_hosts)},
        )
        compute_dir = str(made.directory)
        if made.scratch is None:
            workspace = self.workspace_disk(key)
            home = None if spec.home_path is None else self.home_disk(key)
        else:
            workspace = str(made.scratch)
            home = None if spec.home_path is None else os.path.join(compute_dir, "home")
        if home is not None:
            self._make_home(home, spec.prepared_environment)
        runtime = FakeSandboxSession(
            sandbox=self,
            session_id=compute_dir,
            workspace_key=key,
            durability=spec.durability,
            workspace_path=os.path.realpath(workspace),
            home_dir=None if home is None else os.path.realpath(home),
            spec_env=dict(spec.env),
            image=image,
        )
        self._runtimes[key] = runtime
        if prepared is not None:
            count_create(self.prepared_dir(prepared.cache_key))
        return runtime

    def _prepared_image(self, cache_key: str) -> str | None:
        """The image the environment prepared under ``cache_key`` was prepared from."""
        definition = Path(self.prepared_dir(cache_key), _PREPARED_DEFINITION)
        try:
            return PreparedEnvironment.model_validate_json(definition.read_text(encoding="utf-8")).image
        except OSError as exc:
            raise SandboxError(f"the prepared environment {cache_key} has no definition: {exc}") from exc

    def _make_home(self, home: str, prepared: PreparedEnvironmentRef | None) -> None:
        """Keep an existing home disk (a wake); make a new one from the prepared environment's home, or empty."""
        if os.path.isdir(home):
            return
        if prepared is None:
            _make_dir(home)
            return
        source = os.path.join(self.prepared_dir(prepared.cache_key), _PREPARED_HOME)
        if not os.path.isdir(source):
            raise SandboxError(f"the prepared environment {prepared.cache_key} has no home at {source!r}")
        try:
            shutil.copytree(source, home)
        except OSError as exc:
            raise SandboxError(f"sandbox could not seed the home {home!r} from {source!r}: {exc}") from exc

    # -- teardown ---------------------------------------------------------------------------

    def _as_fake(self, session: ManagedSandboxSession) -> FakeSandboxSession:
        if not isinstance(session, FakeSandboxSession):
            raise SandboxError("sandbox teardown received a foreign session type")
        return session

    async def _end_runtime(self, runtime: FakeSandboxSession) -> None:
        await runtime.end_processes()
        if self._runtimes.get(runtime.workspace_key) is runtime:
            del self._runtimes[runtime.workspace_key]

    async def _destroy_session_resources(self, session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        runtime = self._as_fake(session)
        await self._end_runtime(runtime)
        await remove_compute_directory(Path(runtime.id), end_holder=self._end_held_compute)
        if remove_workspace and runtime.durability == "persistent":
            await self._remove_workspace_disks(runtime.workspace_key)

    async def _sleep_session_resources(self, row: SessionRow, runtime: ManagedSandboxSession | None) -> None:
        """Stop the row's compute, its disks kept: this worker's runtime of it, else its key's listed computes."""
        if row.cache_key is not None:
            check_sleep(self._prepared_image(row.cache_key), self.prepared_dir(row.cache_key))
        await self._end_compute(row, runtime, remove_workspace=False)

    async def _remove_workspace_disks(self, workspace_key: str) -> None:
        _remove_tree(self.workspace_disk(workspace_key))
        _remove_tree(self.home_disk(workspace_key))

    # -- the listing ------------------------------------------------------------------------

    async def _list_labelled_objects(self) -> list[LabelledObject]:
        listed = await list_compute_objects(self._compute_parent(), end_holder=self._end_held_compute)
        # The listing removed the computes whose worker is gone, which no worker's runtime is left to end.
        await end_fallen_processes(self._compute_parent().resolve())
        return listed

    async def _destroy_labelled_object(self, obj: LabelledObject) -> bool:
        return await destroy_compute_object(obj, end_holder=self._end_held_compute)

    async def _end_held_compute(self, compute: StandingCompute) -> None:
        """End a held compute's processes, and this worker's runtime of it where it holds it."""
        runtime = self._runtimes.get(compute.record.workspace_key)
        if runtime is not None and runtime.id == str(compute.directory):
            await self._end_runtime(runtime)
        else:
            await end_compute_processes(compute.directory)

    async def describe_session_objects(self, session: SandboxSession) -> str:
        """The host's account of ``session``'s objects: its directories and the command lines of its processes.

        Raises :class:`SandboxError` where no directory of the session's key is there.
        """
        key = (await session.info()).workspace_key
        places = [
            path
            for path in (*self.compute_dirs(key), self.workspace_disk(key), self.home_disk(key))
            if os.path.isdir(path)
        ]
        if not places:
            raise SandboxError(f"the host shows no directory for workspace {key}")
        listing = [str(path) for place in places for path in [Path(place), *sorted(Path(place).rglob("*"))]]
        runtime = self._runtimes.get(key)
        processes = [] if runtime is None else runtime.command_lines()
        return "\n".join([*listing, *processes])

    # -- prepared environments --------------------------------------------------------------

    async def _prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        """Materialise ``environment`` as its directory: its definition, and a home naming it."""
        check_prepare(environment.image)
        target = self.prepared_dir(environment.cache_key)
        home = os.path.join(target, _PREPARED_HOME)
        _make_dir(home)
        try:
            # The definition's own fields: its cache key is derived from them, never read back.
            definition = environment.model_dump_json(exclude={"cache_key"})
            Path(target, _PREPARED_DEFINITION).write_text(definition, encoding="utf-8")
            Path(home, _PREPARED_HOME_MARK).write_text(environment.cache_key, encoding="utf-8")
        except OSError as exc:
            raise SandboxError(f"sandbox could not prepare {environment.cache_key} in {target!r}: {exc}") from exc
        return PreparedEnvironmentRef(cache_key=environment.cache_key, ref=target)

    async def _remove_prepared_environment(self, ref: PreparedEnvironmentRef) -> None:
        _remove_tree(self.prepared_dir(ref.cache_key))

    # -- readings ---------------------------------------------------------------------------

    async def _report_resources(
        self, row: SessionRow, runtime: ManagedSandboxSession | None
    ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
        return SandboxResourceReading(reason=_UNCAPPED_REASON), SandboxResourceReading(reason=_UNCAPPED_REASON)


# Plain call (not a decorator) so ``FakeSandbox`` keeps its concrete class type; the skeleton
# registry instantiates it and binds the operator-resolved policy onto the instance.
tai42_app.sandboxes.register_sandbox(FakeSandbox)
