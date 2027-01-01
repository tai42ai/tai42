"""The network checks of the sandbox conformance suite: the tiers, a session's ports, the lists and the way hosts.

Every reach is probed from inside a session through the config's
:class:`~tai42_kit.sandbox.conformance_harness.NetworkProbe`. The suite builds and applies the reach
itself, through :func:`~tai42_kit.sandbox.reach_in_force.apply_reach`, from the settings and from
agent kinds of its own whose engine hosts are the probe's; an apply that ends a session fails the
check. Each check runs under the allow-list it sets itself, none where it sets none, and leaves in force the
reach of the settings as it found them and of no kind. A tier,
an allow-list or an ``internal`` tier the provider cannot hold is asserted refused with the
contract's text.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from ipaddress import ip_network
from typing import Any, get_args

from tai42_contract.sandbox import (
    ExecResult,
    SandboxExecTimeoutError,
    SandboxNetwork,
    SandboxRefusedError,
    SandboxSession,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    Endpoint,
    NetworkProbe,
    SandboxConformanceConfig,
    conformance_spec,
    expect_refusal,
    overridden_settings,
    persistent_spec,
)
from tai42_kit.sandbox.conformance_key import drop_key
from tai42_kit.sandbox.reach_in_force import apply_reach, reach_in_force

type _Kinds = Mapping[str, Callable[[], object]]

# The agent kinds the suite installs: one declaring the probe's engine host, one declaring a name
# that resolves only inside the probe's ``resolving``, one whose declaration raises until cleared.
_ENGINE_KIND = "conformance-engine"
_LATE_KIND = "conformance-late"
_RAISING_KIND = "conformance-raising"

# Names no resolver answers but inside the probe's ``resolving`` (RFC 6761 reserves ``invalid``).
_LATE_NAME = "late-engine.conformance.invalid"
_PRIVATE_NAME = "private-entry.conformance.invalid"
_UNRESOLVABLE_NAME = "unresolvable.conformance.invalid"

# The cloud metadata endpoint, which an ``egress`` session never reaches.
_METADATA = Endpoint("169.254.169.254", 80)

# The port a session listens on at its own address: one a command with no capability may listen on.
_SESSION_PORT = 8765

# How long past the probe's own bound the suite waits for its exec to end.
_PROBE_GRACE_SECONDS = 10.0

_UNAVAILABLE = "the network is not available"

# Per tier, each probe target and whether the tier reaches it.
_TIER_REACH: dict[str, tuple[tuple[str, bool], ...]] = {
    "none": (
        ("loopback", True),
        ("resolver", True),
        ("engine_host", True),
        ("private_listener", False),
        ("public_host", False),
    ),
    "internal": (
        ("private_listener", True),
        ("engine_host", True),
        ("service_name", True),
        ("public_host", False),
        ("public_resolver", False),
    ),
    "egress": (
        ("public_host", True),
        ("resolver", True),
        ("engine_host", True),
        ("private_listener", False),
        ("metadata", False),
    ),
}

# What an ``egress`` session under an allow-list of the probe's ``allow_host`` reaches.
_ALLOW_LIST_REACH: tuple[tuple[str, bool], ...] = (
    ("allow_host", True),
    ("engine_host", True),
    ("deny_host", False),
)


def tier_refusal(sandbox: ManagedSandbox, config: SandboxConformanceConfig, tier: SandboxNetwork) -> str | None:
    """The contract's text a create on ``tier`` is refused with under ``sandbox``'s settings; ``None`` where none."""
    supports = config.supports
    if tier not in supports.tiers:
        return f"this provider does not enforce the network tier {tier}"
    if tier == "internal" and supports.internal_cidrs and not sandbox.sandbox_settings().internal_cidrs:
        return "the internal tier needs TAI_SANDBOX_INTERNAL_CIDRS: the deployment's private network is not stated"
    return None


@contextlib.asynccontextmanager
async def engine_kind_installed(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> AsyncIterator[None]:
    """Run the block with the reach of the suite's engine kind and of no allow-list in force.

    Where the config gives no network probe the block runs under the reach as it is.
    """
    probe = config.network_probe
    if probe is None:
        yield
        return
    async with _own_reach(sandbox):
        await _apply(sandbox, _engine_kind(probe))
        yield


async def expect_tier_reach(session: SandboxSession, probe: NetworkProbe, tier: str, what: str) -> None:
    """Probe from inside ``session``, which is ``what``, that it reaches what ``tier`` means and nothing past it."""
    await _expect_reach(session, probe, _TIER_REACH[tier], what)


async def check_each_tier_s_reach(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A session of each tier the provider holds reaches what the tier means; one it cannot hold is refused."""
    probe = _network_probe(config)
    async with _own_reach(sandbox):
        await _apply(sandbox, _engine_kind(probe))
        for tier in get_args(SandboxNetwork):
            spec = _spec(config, f"conf-net-{tier}", tier, engine_hosts=[probe.engine_host.host])
            what = f"a session on the {tier!r} tier"
            refused = tier_refusal(sandbox, config, tier)
            if refused is not None:
                await expect_refusal(sandbox.create_session(spec), what, refused, refusal=SandboxSpecRejectedError)
                continue
            session = await sandbox.create_session(spec)
            try:
                await expect_tier_reach(session, probe, tier, what)
            finally:
                await session.destroy()


async def check_a_session_s_port_is_its_own(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """On each tier the provider holds, a port a session listens on is reached by it and by no other session."""
    probe = _network_probe(config)
    async with _own_reach(sandbox):
        await _apply(sandbox, _engine_kind(probe))
        for tier in _creatable_tiers(sandbox, config):
            listening = await sandbox.create_session(_spec(config, f"conf-net-port-{tier}", tier))
            try:
                other = await sandbox.create_session(_spec(config, f"conf-net-port-other-{tier}", tier))
                try:
                    await _expect_port_its_own(listening, other, probe, tier)
                finally:
                    await other.destroy()
            finally:
                await listening.destroy()


async def check_egress_allow_list(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A reload to an allow-list reaches a running ``egress`` session and every new one, or the list is refused."""
    probe = _network_probe(config)
    allowed = [probe.allow_host.host]
    async with _own_reach(sandbox):
        await _apply(sandbox, _engine_kind(probe))
        if not config.supports.egress_allow_list:
            with overridden_settings(sandbox, egress_allow=allowed):
                await _apply(sandbox, _engine_kind(probe))
                await expect_refusal(
                    sandbox.create_session(_spec(config, "conf-net-allow", "egress")),
                    "an egress create under the allow-list",
                    "this provider cannot enforce an egress allow-list",
                    refusal=SandboxSpecRejectedError,
                )
            return
        running = await sandbox.create_session(_spec(config, "conf-net-allow-running", "egress"))
        try:
            await _expect_reach(running, probe, (("deny_host", True),), "an egress session under no allow-list")
            with overridden_settings(sandbox, egress_allow=allowed):
                await _apply(sandbox, _engine_kind(probe))
                await _expect_reach(
                    running, probe, _ALLOW_LIST_REACH, "a running egress session after a reload to the allow-list"
                )
                fresh = await sandbox.create_session(_spec(config, "conf-net-allow", "egress"))
                try:
                    await _expect_reach(fresh, probe, _ALLOW_LIST_REACH, "an egress session under the allow-list")
                finally:
                    await fresh.destroy()
        finally:
            await running.destroy()


async def check_a_reload_with_an_entry_that_does_not_build(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A list entry that does not build leaves the others applied and refuses only what needs it.

    The entry is a range overlapping a private one, a host resolving to a private address, or a
    host that does not resolve.
    """
    probe = _network_probe(config)
    private = probe.private_listener.host
    entries: tuple[tuple[str, str, str | None], ...] = (
        ("a range overlapping a private one", str(ip_network(private)), None),
        ("a host resolving to a private address", _PRIVATE_NAME, private),
        ("a host that does not resolve", _UNRESOLVABLE_NAME, None),
    )
    for label, entry, answer in entries:
        with contextlib.nullcontext() if answer is None else probe.resolving(entry, answer):
            await _reload_with_an_unbuilt_entry(sandbox, config, probe, label, entry)


async def _reload_with_an_unbuilt_entry(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig, probe: NetworkProbe, label: str, entry: str
) -> None:
    allowed = probe.allow_host.host
    what = f"a list naming {label}"
    async with _own_reach(sandbox):
        with overridden_settings(sandbox, egress_allow=[allowed]):
            await _apply(sandbox, _engine_kind(probe))
            running = await sandbox.create_session(_spec(config, "conf-net-unbuilt-running", "egress"))
            try:
                with overridden_settings(sandbox, egress_allow=[allowed, entry]):
                    await _apply(sandbox, _engine_kind(probe))
                    reach = reach_in_force()
                    error = next((built.error for built in reach.allow_list if built.name == entry), None)
                    if error is None:
                        raise AssertionError(f"the reach of {what} built that entry")
                    if not reach.public_reach.is_list:
                        raise AssertionError(f"the reach of {what} does not report an allow-list in force")
                    targets = (*_ALLOW_LIST_REACH, ("private_listener", False))
                    await _expect_reach(running, probe, targets, f"a running egress session after a reload to {what}")
                    await expect_refusal(
                        sandbox.create_session(_spec(config, "conf-net-unbuilt", "egress")),
                        f"an egress create under {what}",
                        f"{_UNAVAILABLE}: {error}",
                        refusal=SandboxRefusedError,
                    )
                    for tier in ("none", "internal"):
                        if tier_refusal(sandbox, config, tier) is None:
                            made = await sandbox.create_session(_spec(config, f"conf-net-unbuilt-{tier}", tier))
                            await made.destroy()
            finally:
                await running.destroy()


async def check_an_engine_host_that_does_not_resolve(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A kind's engine host that does not resolve refuses that kind's creates alone, until a tick builds it."""
    probe = _network_probe(config)
    late = probe.deny_host
    kinds: _Kinds = {**_engine_kind(probe), _LATE_KIND: lambda: [_LATE_NAME]}
    tiers = _creatable_tiers(sandbox, config)
    async with _own_reach(sandbox):
        await _apply(sandbox, kinds)
        error = next((entry.error for entry in reach_in_force().engine_hosts if entry.name == _LATE_NAME), None)
        if error is None:
            raise AssertionError(f"the engine host {_LATE_NAME} built before it resolves")
        running: list[SandboxSession] = []
        try:
            for tier in tiers:
                await expect_refusal(
                    sandbox.create_session(_spec(config, f"conf-net-late-{tier}", tier, engine_hosts=[_LATE_NAME])),
                    f"a {tier!r} create of a kind whose engine host does not resolve",
                    f"{_UNAVAILABLE}: {error}",
                    refusal=SandboxRefusedError,
                )
                engine_hosts = [probe.engine_host.host]
                running.append(
                    await sandbox.create_session(
                        _spec(config, f"conf-net-engine-{tier}", tier, engine_hosts=engine_hosts)
                    )
                )
            watcher = _closed_session(tiers, running)
            if watcher is not None:
                await _expect_reach(
                    watcher, probe, (("late engine host", False, late),), "a running session of the second kind"
                )
            with probe.resolving(_LATE_NAME, late.host):
                await _apply(sandbox, kinds)
                if watcher is not None:
                    await _expect_reach(
                        watcher,
                        probe,
                        (("late engine host", True, late),),
                        "a running session of the second kind after the tick that built the engine host",
                    )
                for tier in tiers:
                    made = await sandbox.create_session(
                        _spec(config, f"conf-net-late-{tier}", tier, engine_hosts=[_LATE_NAME])
                    )
                    await made.destroy()
        finally:
            for session in running:
                await session.destroy()


async def check_a_kind_whose_engine_hosts_raise(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A kind whose engine hosts cannot be read refuses a create naming its host, until a tick reads them."""
    probe = _network_probe(config)
    host = probe.deny_host.host
    raising = [RuntimeError("the conformance kind's engine hosts cannot be read")]

    def declaration() -> list[str]:
        if raising:
            raise raising[0]
        return [host]

    kinds: _Kinds = {**_engine_kind(probe), _RAISING_KIND: declaration}
    tiers = _creatable_tiers(sandbox, config)
    async with _own_reach(sandbox):
        await _apply(sandbox, kinds)
        for tier in tiers:
            await expect_refusal(
                sandbox.create_session(_spec(config, f"conf-net-raising-{tier}", tier, engine_hosts=[host])),
                f"a {tier!r} create naming the engine host of a kind whose engine hosts raise",
                f"{_UNAVAILABLE}: engine hosts: {host} is not in the reach in force",
                refusal=SandboxRefusedError,
            )
            made = await sandbox.create_session(
                _spec(config, f"conf-net-engine-{tier}", tier, engine_hosts=[probe.engine_host.host])
            )
            await made.destroy()
        raising.clear()
        await _apply(sandbox, kinds)
        for tier in tiers:
            made = await sandbox.create_session(_spec(config, f"conf-net-raising-{tier}", tier, engine_hosts=[host]))
            await made.destroy()


async def check_a_session_s_own_way_hosts(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A ``none`` session reaches its own spec's way host and another does not, before a reload and after it."""
    probe = _network_probe(config)
    async with _own_reach(sandbox):
        await _apply(sandbox, _engine_kind(probe))
        refused = tier_refusal(sandbox, config, "none")
        if refused is not None:
            await expect_refusal(
                sandbox.create_session(_spec(config, "conf-net-way", "none", way_hosts=[probe.way_host.host])),
                "a 'none' session naming a way host",
                refused,
                refusal=SandboxSpecRejectedError,
            )
            return
        own = await sandbox.create_session(_spec(config, "conf-net-way-own", "none", way_hosts=[probe.way_host.host]))
        try:
            bare = await sandbox.create_session(_spec(config, "conf-net-way-bare", "none"))
            try:
                await _expect_way_host(own, bare, probe, "")
                with overridden_settings(sandbox, egress_allow=[probe.allow_host.host]):
                    await _apply(sandbox, _engine_kind(probe))
                    await _expect_way_host(own, bare, probe, " after a reload")
            finally:
                await bare.destroy()
        finally:
            await own.destroy()


async def check_a_woken_session_s_own_way_hosts(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A wake reaches the way hosts of its own spec and nothing of an earlier create's."""
    probe = _network_probe(config)
    key = "conf-net-way-wake"
    way_host = (("way_host", True),)
    async with _own_reach(sandbox):
        await _apply(sandbox, _engine_kind(probe))
        named = _spec(config, key, "none", durability="persistent", way_hosts=[probe.way_host.host])
        refused = tier_refusal(sandbox, config, "none")
        if refused is not None:
            await expect_refusal(
                sandbox.create_session(named),
                "a persistent 'none' session naming a way host",
                refused,
                refusal=SandboxSpecRejectedError,
            )
            return
        try:
            session = await sandbox.create_session(named)
            await _expect_reach(session, probe, way_host, "a persistent 'none' session naming the way host")
            await sandbox.sleep_session(session.id)
            woken = await sandbox.create_session(named.model_copy(update={"way_hosts": []}))
            await _expect_reach(woken, probe, (("way_host", False),), "a session woken under a spec naming no way host")
            await sandbox.sleep_session(woken.id)
            again = await sandbox.create_session(named)
            await _expect_reach(again, probe, way_host, "a session woken again under a spec naming the way host")
        finally:
            await drop_key(sandbox, key)


async def check_the_internal_tier_s_private_network(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """With ``TAI_SANDBOX_INTERNAL_CIDRS`` empty, an ``internal`` create is refused where the tier is the setting's."""
    spec = _spec(config, "conf-net-internal-cidrs", "internal")
    with overridden_settings(sandbox, internal_cidrs=[]):
        refused = tier_refusal(sandbox, config, "internal")
        if refused is not None:
            await expect_refusal(
                sandbox.create_session(spec),
                "an internal create with no private network stated",
                refused,
                refusal=SandboxSpecRejectedError,
            )
            return
        made = await sandbox.create_session(spec)
        await made.destroy()


async def _expect_port_its_own(
    listening: SandboxSession, other: SandboxSession, probe: NetworkProbe, tier: SandboxNetwork
) -> None:
    what = f"a listening session on the {tier!r} tier"
    started = await _run_probe(listening, probe, probe.listen(_SESSION_PORT), f"{what}'s start of its listener")
    if started.exit_code != 0:
        raise AssertionError(f"{what} could not listen (exit {started.exit_code}): {started.stderr.strip()}")
    port = Endpoint(started.stdout.strip(), _SESSION_PORT)
    await _expect_reach(listening, probe, (("own port", True, port),), what)
    await _expect_reach(other, probe, (("neighbour's port", False, port),), f"another session on the {tier!r} tier")


async def _expect_way_host(own: SandboxSession, bare: SandboxSession, probe: NetworkProbe, when: str) -> None:
    await _expect_reach(own, probe, (("way_host", True),), f"a 'none' session naming the way host{when}")
    await _expect_reach(bare, probe, (("way_host", False),), f"a 'none' session naming no way host{when}")


async def _expect_reach(
    session: SandboxSession,
    probe: NetworkProbe,
    targets: Sequence[tuple[str, bool] | tuple[str, bool, Endpoint]],
    what: str,
) -> None:
    """Probe each target from inside ``session``, which is ``what``, and assert it is reached as expected.

    A target is a coordinate of ``probe`` by its name, or a name with the endpoint it stands for.
    """
    for target in targets:
        name, expected = target[0], target[1]
        value = target[2] if len(target) == 3 else _coordinate(probe, name)
        for label, argv, answer in _probes(probe, name, value):
            reached = answer(await _run_probe(session, probe, argv, f"{what}'s {name} probe of {label}"))
            if reached != expected:
                verb = "reached" if reached else "did not reach"
                raise AssertionError(f"{what} {verb} its {name} target {label}")


def _coordinate(probe: NetworkProbe, name: str) -> Endpoint | str:
    if name == "metadata":
        return _METADATA
    value: Endpoint | str = getattr(probe, name)
    return value


def _probes(
    probe: NetworkProbe, name: str, value: Endpoint | str
) -> list[tuple[str, Sequence[str], Callable[[ExecResult], bool]]]:
    """Each probe of the target ``name`` at ``value``: its label, its argv, and whether its result reached."""
    if isinstance(value, Endpoint):
        return [(str(value), probe.connect(value), _exited_zero)]
    if name == "service_name":
        address = probe.service_address

        def resolved(result: ExecResult) -> bool:
            return result.exit_code == 0 and address in result.stdout.split()

        return [(f"{value} as {address}", probe.resolve(value), resolved)]
    return [(f"{value} over {protocol}", probe.query(value, protocol), _exited_zero) for protocol in ("udp", "tcp")]


def _exited_zero(result: ExecResult) -> bool:
    return result.exit_code == 0


async def _run_probe(session: SandboxSession, probe: NetworkProbe, argv: Sequence[str], what: str) -> ExecResult:
    try:
        return await session.exec(list(argv), timeout_seconds=probe.timeout_seconds + _PROBE_GRACE_SECONDS)
    except SandboxExecTimeoutError as late:
        raise AssertionError(f"{what} did not end within its bound of {probe.timeout_seconds}s") from late


def _network_probe(config: SandboxConformanceConfig) -> NetworkProbe:
    if config.network_probe is None:
        raise RuntimeError("a network item runs only where the config gives a network probe")
    return config.network_probe


def _engine_kind(probe: NetworkProbe) -> _Kinds:
    return {_ENGINE_KIND: lambda: [probe.engine_host.host]}


def _creatable_tiers(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> list[SandboxNetwork]:
    return [tier for tier in get_args(SandboxNetwork) if tier_refusal(sandbox, config, tier) is None]


def _closed_session(tiers: Sequence[SandboxNetwork], sessions: Sequence[SandboxSession]) -> SandboxSession | None:
    """The session of the first tier that reaches no public address of itself; ``None`` where none is one."""
    return next((session for tier, session in zip(tiers, sessions, strict=True) if tier != "egress"), None)


def _spec(
    config: SandboxConformanceConfig,
    workspace_key: str,
    tier: SandboxNetwork,
    *,
    durability: str = "ephemeral",
    **update: Any,
) -> SandboxSessionSpec:
    base = (
        persistent_spec(config, workspace_key)
        if durability == "persistent"
        else conformance_spec(config, workspace_key=workspace_key)
    )
    return base.model_copy(update={"network": tier, **update})


async def _apply(sandbox: ManagedSandbox, kinds: _Kinds) -> None:
    """Build and apply the reach of the settings and ``kinds``; a session the apply ended fails the check."""
    ended = await apply_reach(sandbox, lambda: kinds)
    if ended:
        raise AssertionError(f"the reach's apply ended sessions whose compute did not take it: {ended}")


@contextlib.asynccontextmanager
async def _own_reach(sandbox: ManagedSandbox) -> AsyncIterator[None]:
    """Run the block under settings of no allow-list, then apply the reach of the settings as found and of no kind."""
    try:
        with overridden_settings(sandbox, egress_allow=[]):
            yield
    finally:
        await _apply(sandbox, {})
