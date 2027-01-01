"""The conformance harness: what a provider tells the suite, the policy it binds, the specs, stops, file looks and tars.

Two harness rules: every spec pins ``network="egress"`` explicitly, and the suite binds a permissive
:class:`SandboxPolicy` before driving ``create_session`` (an unbound policy is a loud programming error). The
spec-reject case is PARAMETERIZED per provider — what one provider cannot honor
(an unenforceable cap, an unsupported durability tier) differs from the next.
A case whose command starts a process that leaves its process group stops it
with :func:`stop_descendant`.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import tarfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxPolicy,
    SandboxRefusedError,
    SandboxSession,
    SandboxSessionSpec,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox import ledger
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.time_testing import park_until

if TYPE_CHECKING:
    from redis.asyncio import Redis as AsyncRedis

    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.claims import ClaimRenewal
    from tai42_kit.sandbox.ledger import SessionRow
    from tai42_kit.sandbox.session import ManagedSandboxSession
    from tai42_kit.sandbox.settings import SandboxSettings


type Primitive = Callable[..., Awaitable[Any]]
"""A provider primitive as :func:`wrapped_primitive` hands it to a wrap, and as the wrap gives it back."""

# The caps the suite asks for.
SUITE_CPU = 0.5
SUITE_MEMORY_MB = 128

# An exec output bound no case's output reaches.
_BEYOND_ANY_OUTPUT = 1 << 62

# The bound of the one-shot exec that stops a descendant a case started.
_DESCENDANT_STOP_TIMEOUT_SECONDS = 10.0

# The ``timeout_seconds`` of each one-shot exec that looks for, reads or removes a case's files.
_FILE_LOOK_TIMEOUT_SECONDS = 30.0

# The shell scripts of a look for the file named by their first argument, and of a read of it:
# the shell's built-in ``test``, which ``PATH`` overrides only where it holds a folder with a
# ``test`` before a ``%builtin`` entry (dash); a read of a file not there exits 3.
_FILE_LOOK_SCRIPT = 'test -e "$1"'
_FILE_READ_SCRIPT = 'test -e "$1" || exit 3; cat "$1"'


# A tar of no entry: its two end-of-archive blocks.
EMPTY_TAR = bytes(1024)

# The kinds of entry :func:`tar_of` writes with no value, to the type each has in a tar.
_VALUELESS_TYPES = {"dir": tarfile.DIRTYPE, "fifo": tarfile.FIFOTYPE, "chr": tarfile.CHRTYPE}

# The suite's definition whose key alone a case uses: valid, with no packages, and never built.
KEY_ONLY_ENVIRONMENT = PreparedEnvironment(base_image="conformance:unbuilt", home_path="/home/conformance")

# The files verbs a provider may answer with the refusal of a verb it lacks, as a config names them.
REFUSABLE_VERBS: frozenset[str] = frozenset({"list_dir", "directory_transfer"})


@dataclass(frozen=True)
class EnvironmentTemplate:
    """A prepared environment the provider's form honours, naming one package per list it installs.

    Each of ``probes`` is a command run by its bare name in a session on the environment, which exits 0
    only where its package's command is found on ``PATH``.
    """

    definition: PreparedEnvironment
    probes: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class SandboxConformanceConfig:
    """What a provider tells the suite about its own runtime.

    ``image`` is any reference the provider accepts, ``home_path`` the home of its user, the
    session's home of every spec that names no other. ``make_peer`` builds a second instance of
    the provider — a second worker —, whose ledger the suite puts on ``redis_url``, the Redis the
    provider under test keeps its own on. ``supports`` is what the provider's
    :meth:`~tai42_kit.sandbox.provider_seam.ProviderPrimitives.capabilities` answer: the suite
    asserts it is, and runs each case that needs a facet as the act where the provider offers it
    and as the refusal where it does not.

    ``describe`` is the hosting layer's own account, as text, of the compute object of the session
    a ledger row holds and of every exec in flight in it: what an operator of the hosting layer
    reads of them without entering the session — the object as the hosting API describes it, and
    each exec's record as the hosting layer holds or received it; it raises where the hosting layer
    shows no object for the session.

    ``reject_specs`` are the specs THIS provider must reject loudly (an unenforceable cap, an
    unsupported durability tier) — parameterized because it differs per provider.
    ``check_persistent_survives`` runs the items of a persistent session; a single-tier provider
    sets it False and lists a persistent spec in ``reject_specs`` instead. ``refused_verbs`` names
    the verbs of :data:`REFUSABLE_VERBS` the provider answers with the refusal of a verb it lacks:
    the suite asserts that refusal in each such item's place. ``network_probe`` turns the items that
    probe a session's reach on, and is how they probe it. A provider that cannot put a home at any
    path a spec names — one whose home is mounted at one path, or whose every process is on the
    host's own filesystem — sets ``check_home_path`` False. ``environment_template`` is the one
    environment every item that prepares one prepares: a provider that prepares environments names one.

    ``cap_refusal`` is the exact refusal the provider gives the suite's caps, at the question of the caps
    alone and at a session asking them, where the runtime behind it holds no cap the provider offers;
    ``None`` where it holds them.
    """

    image: str
    make_peer: Callable[[], ManagedSandbox]
    describe: Callable[[SessionRow], Awaitable[str]]
    redis_url: str
    supports: ProviderCapabilities
    reject_specs: Sequence[SandboxSessionSpec] = field(default_factory=tuple)
    check_persistent_survives: bool = True
    refused_verbs: frozenset[str] = frozenset()
    network_probe: NetworkProbe | None = None
    home_path: str = "/home/conformance"
    check_home_path: bool = True
    environment_template: EnvironmentTemplate | None = None
    cap_refusal: str | None = None

    def __post_init__(self) -> None:
        """Refuse a refused verb the suite does not know, and a provider preparing environments with no template."""
        unknown = sorted(self.refused_verbs - REFUSABLE_VERBS)
        if unknown:
            raise ValueError(f"refused_verbs names verbs the suite does not know: {unknown}")
        if self.supports.environment is not None and self.environment_template is None:
            raise ValueError("the provider prepares environments and the config names no environment template")


@dataclass(frozen=True)
class Endpoint:
    """An IP address and a port a probe connects to."""

    host: str
    port: int

    def __str__(self) -> str:
        """The endpoint as ``host:port``, an IPv6 host in brackets."""
        return f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"


@dataclass(frozen=True)
class NetworkProbe:
    """How the network items probe a session's reach from inside it, and the coordinates they probe.

    Each probe is an argv run in the session through ``exec`` that ends within ``timeout_seconds``,
    exit 0 where it reached: ``connect`` a TCP connect to an endpoint; ``query`` a port-53 query to
    a resolver's address over ``udp`` or ``tcp``; ``resolve`` a lookup of a name through the
    session's own resolver, printing each address it answers, one a line. ``listen`` is run the same
    way: it starts a listener that takes every TCP connection to a port at the session's own address
    and stays once the argv has ended, exit 0 with that address printed once it listens.

    ``loopback`` listens on the session's loopback and ``resolver`` is the session's own resolver.
    ``private_listener`` listens at an address of the deployment's private network, inside
    ``TAI_SANDBOX_INTERNAL_CIDRS`` where the provider's ``internal`` tier is the setting's;
    ``public_host`` is a public endpoint that answers and ``public_resolver`` a public address
    answering on port 53; ``service_name`` is a deployment service's name, ``service_address`` its
    private address. ``allow_host`` and ``deny_host`` are two public endpoints that answer;
    ``engine_host`` is one the suite's agent kinds declare as an engine host; ``way_host`` one no kind
    declares. ``resolving`` is the block during which the platform's resolver, the one the reach
    build and a create's way hosts are resolved on, answers a name with an address.
    """

    connect: Callable[[Endpoint], Sequence[str]]
    query: Callable[[str, Literal["udp", "tcp"]], Sequence[str]]
    resolve: Callable[[str], Sequence[str]]
    listen: Callable[[int], Sequence[str]]
    timeout_seconds: float
    loopback: Endpoint
    resolver: str
    private_listener: Endpoint
    public_host: Endpoint
    public_resolver: str
    service_name: str
    service_address: str
    allow_host: Endpoint
    deny_host: Endpoint
    engine_host: Endpoint
    way_host: Endpoint
    resolving: Callable[[str, str], contextlib.AbstractContextManager[None]]


def permissive_policy() -> SandboxPolicy:
    """The most permissive policy: egress ceiling wide open, no isolation floor, persistent allowed.

    The suite binds it so only a PROVIDER inability — never the policy chokepoint — can reject
    a conformance spec.
    """
    return SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)


def conformance_spec(
    config: SandboxConformanceConfig,
    *,
    workspace_key: str | None = "conf-ws",
    durability: str = "ephemeral",
    ttl_seconds: int | None = 300,
    env: dict[str, SecretStr] | None = None,
    labels: dict[str, str] | None = None,
    home_path: str | None = None,
) -> SandboxSessionSpec:
    """A conformance spec with ``network`` pinned to ``egress``.

    Its home is the config's where ``home_path`` names none.
    """
    return SandboxSessionSpec(
        image=config.image,
        workspace_key=workspace_key,
        durability=durability,  # pyright: ignore[reportArgumentType]
        network="egress",
        ttl_seconds=ttl_seconds,
        env=env or {},
        labels=labels or {},
        home_path=config.home_path if home_path is None else home_path,
    )


def persistent_spec(config: SandboxConformanceConfig, workspace_key: str, **fields: Any) -> SandboxSessionSpec:
    """A :func:`conformance_spec` of a persistent session on ``workspace_key``."""
    return conformance_spec(config, workspace_key=workspace_key, durability="persistent", **fields)


def environment_template_of(config: SandboxConformanceConfig) -> EnvironmentTemplate:
    """The config's environment template, which it names wherever the provider prepares environments."""
    template = config.environment_template
    assert template is not None  # noqa: S101 (the config names a template wherever the provider prepares environments)
    return template


def suite_caps_refusal(config: SandboxConformanceConfig) -> str | None:
    """The refusal the suite's caps get: the kit's where the provider offers none, else the config's own."""
    if not config.supports.caps:
        return "this provider does not enforce the resource caps cpu, memory_mb"
    return config.cap_refusal


async def moment_past_retention(sandbox: ManagedSandbox, cache_key: str) -> datetime:
    """Two retentions past the last use ``cache_key``'s row records, or past now where that is later.

    A key no row names raises.
    """
    row = next((row for row in await sandbox.environment_ledger.list_rows() if row.cache_key == cache_key), None)
    if row is None:
        raise AssertionError(f"no row names the prepared environment {cache_key}")
    retention = timedelta(seconds=sandbox.sandbox_settings().prepared_environment_retention_seconds)
    used = [datetime.fromisoformat(row.last_used_at)] if row.last_used_at else []
    return max([sandbox._now(), *used]) + retention * 2


async def free_environment_key(sandbox: ManagedSandbox, definition: PreparedEnvironment) -> None:
    """Free ``definition``'s key through the retention run past its last use; a key still holding a row raises."""
    environments = sandbox.environment_ledger
    if definition.cache_key not in {row.cache_key for row in await environments.list_rows()}:
        return
    with moved_clock(sandbox, await moment_past_retention(sandbox, definition.cache_key)):
        await sandbox.remove_expired_prepared_environments()
    if definition.cache_key in {row.cache_key for row in await environments.list_rows()}:
        raise AssertionError(
            f"the retention past its last use did not remove the prepared environment {definition.cache_key}"
        )


async def stop_descendant(session: SandboxSession, argv: Sequence[str], case: str) -> None:
    """Stop, through the one-shot exec ``argv``, the descendant the ``case`` case started; a failed stop fails it.

    A case whose command starts a process that leaves its process group stops that process
    itself, since a provider whose execs run as host processes leaves it running past the session.
    """
    result = await session.exec(list(argv), timeout_seconds=_DESCENDANT_STOP_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        raise AssertionError(
            f"the {case} case could not stop the descendant it started"
            f" (exit {result.exit_code}): {result.stderr.strip()}"
        )


async def make_symbolic_link(session: SandboxSession, target: str, link: str) -> None:
    """Make, through a one-shot exec in the workspace, the symbolic link ``link`` to ``target``; a failed one fails."""
    result = await session.exec(["ln", "-s", target, link], timeout_seconds=30)
    if result.exit_code != 0:
        raise AssertionError(f"the symbolic link {link!r} could not be made (exit {result.exit_code}): {result.stderr}")


async def has_file(session: SandboxSession, name: str) -> bool:
    """Whether the file ``name``, in the session's working directory, is there, as a one-shot exec finds it."""
    result = await session.exec(["sh", "-c", _FILE_LOOK_SCRIPT, "sh", name], timeout_seconds=_FILE_LOOK_TIMEOUT_SECONDS)
    if result.exit_code not in (0, 1):
        raise AssertionError(f"the look for {name} exited {result.exit_code}: {result.stderr.strip()}")
    return result.exit_code == 0


async def read_file(session: SandboxSession, name: str) -> str | None:
    """The text of the file ``name`` in the session's working directory, read by a one-shot exec; ``None`` if absent."""
    result = await session.exec(["sh", "-c", _FILE_READ_SCRIPT, "sh", name], timeout_seconds=_FILE_LOOK_TIMEOUT_SECONDS)
    if result.exit_code == 3:
        return None
    if result.exit_code != 0:
        raise AssertionError(f"the read of {name} exited {result.exit_code}: {result.stderr.strip()}")
    return result.stdout


async def remove_files(session: SandboxSession, *names: str) -> None:
    """Remove the files ``names`` from the session's working directory, those not there included."""
    result = await session.exec(["rm", "-f", *names], timeout_seconds=_FILE_LOOK_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        raise AssertionError(f"the files {names} could not be removed (exit {result.exit_code}): {result.stderr}")


async def runtime_of(session: SandboxSession) -> ManagedSandboxSession:
    """The provider's runtime session of ``session``'s compute, as the kit session builds it at each act.

    For a case that acts on the runtime past the kit session's bounds and containment.
    """
    if not isinstance(session, KitSandboxSession):
        raise TypeError(f"{session!r} is no kit session")
    return await session._read_runtime()


@contextlib.contextmanager
def ledger_on(client: AsyncRedis) -> Iterator[None]:
    """Keep every sandbox ledger on ``client`` for the block: what ``default_ledger_client`` yields.

    ``client`` decodes responses, as the kit's own ledger client does.
    """
    saved = ledger.default_ledger_client

    @contextlib.asynccontextmanager
    async def _client(_settings: SandboxSettings) -> AsyncIterator[AsyncRedis]:
        yield client

    ledger.default_ledger_client = _client
    try:
        yield
    finally:
        ledger.default_ledger_client = saved


@contextlib.contextmanager
def moved_clock(sandbox: ManagedSandbox, instant: datetime) -> Iterator[None]:
    """Hold the kit's clock of ``sandbox`` at ``instant`` for the block (its ``_now`` seam)."""
    sandbox._now = lambda: instant  # type: ignore[method-assign]
    try:
        yield
    finally:
        del sandbox._now


@contextlib.contextmanager
def overridden_settings(sandbox: ManagedSandbox, **update: Any) -> Iterator[SandboxSettings]:
    """Run the block with ``sandbox``'s ``TAI_SANDBOX_`` settings changed by ``update``."""
    saved = sandbox._sandbox_settings_override
    changed = sandbox.sandbox_settings().model_copy(update=update)
    sandbox._sandbox_settings_override = changed
    try:
        yield changed
    finally:
        sandbox._sandbox_settings_override = saved


def output_bound_out_of_reach(sandbox: ManagedSandbox) -> contextlib.AbstractContextManager[SandboxSettings]:
    """Run the block with ``sandbox``'s exec output bound past any output a case produces.

    For a case about an exec's deadline whose command writes without pause until its kill, so
    the bound never ends the exec first.
    """
    return overridden_settings(sandbox, exec_output_max_bytes=_BEYOND_ANY_OUTPUT)


async def no_claim_to_lose() -> None:
    """The renewal a primitive is handed where it is called outside any claim: there is no claim to lose."""


@contextlib.contextmanager
def wrapped_primitive(owner: object, name: str, wrap: Callable[[Primitive], Primitive]) -> Iterator[None]:
    """Run the block with the method ``name`` of the object ``owner`` replaced by ``wrap`` of it.

    A block inside another's wrap of the same method wraps that one, and gives it back.
    """
    original = getattr(owner, name)
    wrapped_already = name in vars(owner)
    setattr(owner, name, wrap(original))
    try:
        yield
    finally:
        if wrapped_already:
            setattr(owner, name, original)
        else:
            delattr(owner, name)


def raising(error: BaseException) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap whose primitive raises ``error``."""

    def _wrap(_original: Primitive) -> Primitive:
        async def _raise(*_args: Any, **_kwargs: Any) -> Any:
            raise error

        return _raise

    return _wrap


def raising_once_done(error: BaseException) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap whose primitive does its act, then raises ``error``."""

    def _wrap(original: Primitive) -> Primitive:
        async def _done_then_raise(*args: Any, **kwargs: Any) -> Any:
            await original(*args, **kwargs)
            raise error

        return _done_then_raise

    return _wrap


def raising_on(argument: object, error: BaseException) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap whose primitive raises ``error`` where its first argument is ``argument``."""

    def _wrap(original: Primitive) -> Primitive:
        async def _raise_on(first: object, *args: Any, **kwargs: Any) -> Any:
            if first == argument:
                raise error
            return await original(first, *args, **kwargs)

        return _raise_on

    return _wrap


def delayed(seconds: float) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap whose primitive runs ``seconds`` late."""

    def _wrap(original: Primitive) -> Primitive:
        async def _late(*args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(seconds)
            return await original(*args, **kwargs)

        return _late

    return _wrap


def recorded(calls: list[tuple[Any, ...]]) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap that appends each call's arguments to ``calls``."""

    def _wrap(original: Primitive) -> Primitive:
        async def _record(*args: Any, **kwargs: Any) -> Any:
            calls.append(args)
            return await original(*args, **kwargs)

        return _record

    return _wrap


def held(reached: asyncio.Event, released: asyncio.Event, *, done: bool = False) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap whose primitive sets ``reached`` and waits for ``released``.

    It waits before its act, or with ``done`` after it.
    """

    def _wrap(original: Primitive) -> Primitive:
        async def _hold() -> None:
            reached.set()
            await park_until(released)

        async def _held(*args: Any, **kwargs: Any) -> Any:
            if not done:
                await _hold()
            answer = await original(*args, **kwargs)
            if done:
                await _hold()
            return answer

        return _held

    return _wrap


def unanswered(reached: asyncio.Event, *, done: bool = False) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap whose primitive sets ``reached`` and never answers; ``done``: once it acted."""
    return held(reached, asyncio.Event(), done=done)


def _once(act: Callable[[], Awaitable[object]]) -> Callable[[], Awaitable[None]]:
    """``act``, run at the first await of the returned callable and at no later one."""
    pending = [act]

    async def _run_once() -> None:
        if pending:
            await pending.pop()()

    return _run_once


def preceded_by(
    act: Callable[[], Awaitable[object]],
) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap that runs ``act`` before the primitive's first call."""
    first = _once(act)

    def _wrap(original: Primitive) -> Primitive:
        async def _run(*args: Any, **kwargs: Any) -> Any:
            await first()
            return await original(*args, **kwargs)

        return _run

    return _wrap


def followed_by(
    act: Callable[[], Awaitable[object]],
) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap that runs ``act`` once the primitive's first call returned."""
    first = _once(act)

    def _wrap(original: Primitive) -> Primitive:
        async def _run(*args: Any, **kwargs: Any) -> Any:
            answer = await original(*args, **kwargs)
            await first()
            return answer

        return _run

    return _wrap


def renewed_after(
    act: Callable[[], Awaitable[object]],
) -> Callable[[Primitive], Primitive]:
    """A :func:`wrapped_primitive` wrap whose primitive runs ``act``, then awaits the renewal it was handed.

    The renewal is the primitive's last positional argument; the primitive runs after it returns.
    """

    def _wrap(original: Primitive) -> Primitive:
        async def _run(*args: Any, **kwargs: Any) -> Any:
            await act()
            await cast("ClaimRenewal", args[-1])()
            return await original(*args, **kwargs)

        return _run

    return _wrap


async def recovered_beside(
    sandbox: ManagedSandbox, peer: ManagedSandbox, end: Callable[[], Awaitable[object]]
) -> list[str]:
    """Run ``end`` with ``peer``'s recovery between its end of the compute and its write; the recovery's acts."""
    acts: list[str] = []

    async def _recover() -> None:
        acts.extend(await peer.recover_orphans())

    with wrapped_primitive(sandbox, "_destroy_compute", followed_by(_recover)):
        await end()
    return acts


async def expect_refused(sandbox: ManagedSandbox, verb: str, call: Awaitable[object]) -> None:
    """Await ``call`` and assert it is the refusal of a verb the provider lacks, naming the provider."""
    try:
        await call
    except SandboxVerbNotSupportedError as refused:
        if f"not supported by {type(sandbox).__name__}" not in str(refused):
            raise AssertionError(f"the refusal of {verb} does not name the provider: {refused}") from refused
        return
    raise AssertionError(f"{verb} is named refused for the provider but was not refused")


async def expect_refusal(
    call: Awaitable[object], what: str, text: str | None = None, *, refusal: type[SandboxRefusedError]
) -> None:
    """Await ``call``, which is ``what``, and assert it is refused: a ``refusal``, carrying ``text`` where given.

    A session a create made in place of its refusal is destroyed.
    """
    try:
        made = await call
    except refusal as refused:
        if text is not None and str(refused) != text:
            raise AssertionError(f"the refusal of {what} does not carry the contract's text: {refused}") from refused
        return
    except SandboxRefusedError as refused:
        raise AssertionError(f"{what} was refused as a {type(refused).__name__}, not a {refusal.__name__}") from refused
    except SandboxError as failed:
        raise AssertionError(f"{what} raised a failure, not a refusal: {failed!r}") from failed
    if isinstance(made, SandboxSession):
        await made.destroy()
    raise AssertionError(f"{what} was not refused")


async def expect_failure(call: Awaitable[object], what: str, failure: BaseException) -> SandboxError:
    """Await ``call``, which is ``what``, and return the failure it raises, of no refusal's kind.

    It is ``failure`` itself, failures together holding it, or one with it as the cause; another
    failure is raised as it is.
    """
    try:
        await call
    except SandboxRefusedError as refused:
        raise AssertionError(f"{what} raised a refusal, not a failure: {refused!r}") from refused
    except SandboxError as failed:
        grouped = isinstance(failed, BaseExceptionGroup) and failed.subgroup(lambda error: error is failure) is not None
        if failed is not failure and failed.__cause__ is not failure and not grouped:
            raise
        return failed
    raise AssertionError(f"{what} reported done")


async def expect_file_as_put(session: SandboxSession, path: str, expected: bytes, clause: str) -> None:
    """Read ``path`` and assert it holds ``expected``; a missing file breaks the clause as altered bytes do."""
    try:
        held = await session.get_file(path)
    except SandboxFileNotFoundError as missing:
        raise AssertionError(clause) from missing
    if held != expected:
        raise AssertionError(clause)


async def expect_exec_works(session: SandboxSession, what: str) -> None:
    """Run ``true`` in ``session`` and assert it exits 0; ``what`` is that exec."""
    ran = await session.exec(["true"], timeout_seconds=30)
    if ran.exit_code != 0:
        raise AssertionError(f"{what} failed: {ran}")


def with_permissive_policy[S: ManagedSandbox](sandbox: S) -> S:
    """``sandbox`` with the permissive policy bound, as a conformance check drives a provider."""
    sandbox.bind_policy(permissive_policy())
    return sandbox


def peer_of(config: SandboxConformanceConfig) -> ManagedSandbox:
    """A second worker: a new instance of the provider, its ledger on ``redis_url``, the suite's policy bound."""
    peer = with_permissive_policy(config.make_peer())
    peer._sandbox_settings_override = peer.sandbox_settings().model_copy(update={"redis_url": config.redis_url})
    return peer


def tar_of(*entries: tuple[str, str, bytes | str | None]) -> bytes:
    """A tar stream of ``(kind, name, value)`` entries.

    A ``file`` holds the bytes ``value``; a ``sym`` or a ``hard`` links to ``value``; a ``dir``, a ``fifo`` and a
    ``chr``, a character device, take no value.
    """
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for kind, name, value in entries:
            entry = tarfile.TarInfo(name)
            if kind == "file":
                if not isinstance(value, bytes):
                    raise TypeError(f"the file entry {name!r} holds {value!r}, not bytes")
                entry.size = len(value)
                archive.addfile(entry, io.BytesIO(value))
            elif kind in _VALUELESS_TYPES:
                if value is not None:
                    raise TypeError(f"the {kind} entry {name!r} holds {value!r}, but a {kind} takes no value")
                entry.type = _VALUELESS_TYPES[kind]
                archive.addfile(entry)
            elif kind in ("sym", "hard"):
                if not isinstance(value, str):
                    raise TypeError(f"the link entry {name!r} links to {value!r}, not a path")
                entry.type = tarfile.SYMTYPE if kind == "sym" else tarfile.LNKTYPE
                entry.linkname = value
                archive.addfile(entry)
            else:
                raise ValueError(f"the entry {name!r} is of no tar entry kind: {kind!r}")
    return stream.getvalue()
