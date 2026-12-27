"""The reach in force: the create's network refusals at step 2, and the one act that builds and applies the reach."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from ipaddress import ip_network
from typing import Any

import pytest
from tai42_contract.sandbox import (
    SandboxActsFailedError,
    SandboxError,
    SandboxRefusedError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import ClaimRenewal, SandboxSettings
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.ledger import CreateOutcome, SessionRow
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.sandbox.reach_in_force import (
    apply_reach,
    public_reach_in_force_is_list,
    put_reach_in_force,
    reach_in_force,
)
from tai42_kit.time_testing import park_until, wait_reached

from .fakes import FakeSandbox, NetworkSandbox, session_spec
from .session_ways import arrange, kept_disks_recorded, persistent_spec, row_of

_NO_KINDS: Callable[[], Mapping[str, Callable[[], object]]] = dict


def _reach(
    *, allow: tuple[ReachEntry, ...] = (), engine: tuple[ReachEntry, ...] = (), kinds: tuple[ReachEntry, ...] = ()
) -> ReachPolicy:
    return ReachPolicy(allow_list=allow, engine_hosts=engine, unread_kinds=kinds)


def _built(name: str, cidr: str) -> ReachEntry:
    return ReachEntry(name, (ip_network(cidr),))


def _kinds(**declarations: Callable[[], object]) -> Callable[[], Mapping[str, Callable[[], object]]]:
    return lambda: declarations


def _sandbox(sandbox: FakeSandbox | None = None) -> FakeSandbox:
    return with_permissive_policy(sandbox or FakeSandbox())


async def _refusal(sandbox: FakeSandbox, spec: SandboxSessionSpec) -> str:
    """The text ``spec``'s create is refused with; nothing of the session written or made."""
    rows_before = await sandbox.session_ledger.list_rows()
    acts_before = list(sandbox.acts)
    with pytest.raises(SandboxRefusedError) as refused:
        await sandbox.create_session(spec)
    assert await sandbox.session_ledger.list_rows() == rows_before
    assert sandbox.acts == acts_before
    return str(refused.value)


# --- the create's refusals ---------------------------------------------------


async def test_a_create_with_no_reach_in_force_is_a_wiring_fault() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()

    with pytest.raises(SandboxError, match="no sandbox reach is in force") as raised:
        await sandbox.create_session(session_spec())

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert await sandbox.session_ledger.list_rows() == []


async def test_an_internal_create_is_refused_while_the_deployment_states_no_cidrs() -> None:
    sandbox = _sandbox(NetworkSandbox())

    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(network="internal"))
    assert await _refusal(sandbox, session_spec(network="internal", durability="persistent")) == (
        "the internal tier needs TAI_SANDBOX_INTERNAL_CIDRS: the deployment's private network is not stated"
    )


async def test_an_internal_create_goes_on_once_the_cidrs_are_stated() -> None:
    sandbox = _sandbox(NetworkSandbox(settings=SandboxSettings(internal_cidrs=["10.0.0.0/8"])))

    await sandbox.create_session(session_spec(network="internal"))


async def test_a_provider_that_does_not_read_the_cidrs_takes_an_internal_create_without_them() -> None:
    await _sandbox().create_session(session_spec(network="internal"))


async def test_an_engine_host_that_did_not_build_refuses_the_create_with_its_error() -> None:
    error = "engine hosts: gone.example.com does not resolve"
    put_reach_in_force(_reach(engine=(ReachEntry("gone.example.com", error=error),)))

    for network in ("none", "internal", "egress"):
        assert await _refusal(_sandbox(), session_spec(network=network, engine_hosts=["gone.example.com"])) == (
            f"the network is not available: {error}"
        )


async def test_an_engine_host_no_entry_holds_is_refused_as_not_in_the_reach() -> None:
    put_reach_in_force(_reach(kinds=(ReachEntry("agent kind broken", error="agent kind broken declares no ..."),)))

    assert await _refusal(_sandbox(), session_spec(network="none", engine_hosts=["engine.example.com"])) == (
        "the network is not available: engine hosts: engine.example.com is not in the reach in force"
    )


async def test_an_allow_list_entry_that_did_not_build_refuses_an_egress_create_alone() -> None:
    error = "TAI_SANDBOX_EGRESS_ALLOW: gone.example.com does not resolve"
    put_reach_in_force(
        _reach(allow=(_built("192.0.2.0/24", "192.0.2.0/24"), ReachEntry("gone.example.com", error=error)))
    )
    sandbox = _sandbox(NetworkSandbox(settings=SandboxSettings(internal_cidrs=["10.0.0.0/8"])))

    assert await _refusal(sandbox, session_spec(network="egress")) == f"the network is not available: {error}"
    await sandbox.create_session(session_spec(network="none", workspace_key="ws-none"))
    await sandbox.create_session(session_spec(network="internal", workspace_key="ws-internal"))


async def test_a_session_whose_engine_hosts_built_goes_on_whatever_another_hosts_entry() -> None:
    put_reach_in_force(
        _reach(
            engine=(
                _built("engine.example.com", "93.184.216.34/32"),
                ReachEntry("gone.example.com", error="engine hosts: gone.example.com does not resolve"),
            )
        )
    )

    await _sandbox().create_session(session_spec(network="none", engine_hosts=["engine.example.com"]))


async def test_the_way_hosts_addresses_reach_the_providers_write(names: dict[str, list[str]]) -> None:
    names["way.example.com"] = ["93.184.216.34", "2606:2800:220:1::1"]
    names["other.example.com"] = ["93.184.216.35"]
    sandbox = _sandbox()
    seen: list[tuple[str, ...]] = []
    create_compute = sandbox._create_compute

    async def _recording(
        row: SessionRow, spec: SandboxSessionSpec, addresses: Any, environment: Any, renew: ClaimRenewal
    ) -> Any:
        seen.append(tuple(addresses))
        return await create_compute(row, spec, addresses, environment, renew)

    sandbox._create_compute = _recording  # type: ignore[method-assign]
    await sandbox.create_session(session_spec(way_hosts=["way.example.com", "other.example.com"]))
    await sandbox.create_session(session_spec(workspace_key="ws-2"))

    assert seen == [("93.184.216.34", "2606:2800:220:1::1", "93.184.216.35"), ()]


@pytest.mark.parametrize(
    ("answers", "text"),
    [
        ([], "the network is not available: way hosts: way.example.com does not resolve"),
        (
            ["10.1.2.3"],
            "the network is not available: way hosts: way.example.com resolves to 10.1.2.3, a private address",
        ),
    ],
)
async def test_a_way_host_that_does_not_build_refuses_that_create(
    names: dict[str, list[str]], answers: list[str], text: str
) -> None:
    if answers:
        names["way.example.com"] = answers
    sandbox = _sandbox()

    assert await _refusal(sandbox, session_spec(network="none", way_hosts=["way.example.com"])) == text
    await sandbox.create_session(session_spec(network="none", workspace_key="ws-2"))


async def test_a_wake_is_refused_at_the_same_step_its_row_left_asleep() -> None:
    sandbox = _sandbox()
    session = await sandbox.create_session(session_spec(durability="persistent"))
    await sandbox.sleep_session(session.id)
    asleep = await sandbox.read_session(session.id)

    spec = session_spec(durability="persistent", engine_hosts=["engine.example.com"])
    assert await _refusal(sandbox, spec) == (
        "the network is not available: engine hosts: engine.example.com is not in the reach in force"
    )
    assert await sandbox.read_session(session.id) == asleep


async def test_an_adoption_over_kept_disks_is_refused_before_any_write() -> None:
    sandbox = _sandbox()
    assert await arrange(sandbox, CreateOutcome.ADOPTION) is None
    error = "engine hosts: gone.example.com does not resolve"
    put_reach_in_force(_reach(engine=(ReachEntry("gone.example.com", error=error),)))

    assert await _refusal(sandbox, persistent_spec(engine_hosts=["gone.example.com"])) == (
        f"the network is not available: {error}"
    )
    assert await row_of(sandbox) is None
    assert await kept_disks_recorded(sandbox)
    assert sandbox.created_specs == []


# --- whether the public reach in force is a list's ---------------------------


def test_no_reach_in_force_is_no_list_s_reach() -> None:
    put_reach_in_force(None)

    assert public_reach_in_force_is_list() is False


@pytest.mark.parametrize(("allow", "is_list"), [((), False), ((_built("192.0.2.0/24", "192.0.2.0/24"),), True)])
def test_a_reach_in_force_answers_whether_its_public_reach_is_a_list_s(
    allow: tuple[ReachEntry, ...], is_list: bool
) -> None:
    put_reach_in_force(_reach(allow=allow))

    assert public_reach_in_force_is_list() is is_list


# --- the act that builds and applies the reach ------------------------------


async def test_the_act_builds_the_reach_holds_it_in_force_and_applies_it(names: dict[str, list[str]]) -> None:
    names["engine.example.com"] = ["93.184.216.34"]
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=["192.0.2.0/24"])))

    assert await apply_reach(sandbox, _kinds(one=lambda: ["engine.example.com"]), tick=False) == []

    reach = reach_in_force()
    assert sandbox.applied_reaches == [reach]
    assert reach.public_reach.addresses == (ip_network("192.0.2.0/24"),)
    assert reach.engine_host_addresses == (ip_network("93.184.216.34/32"),)


async def test_the_reach_in_force_outlives_the_provider_instance_that_applied_it() -> None:
    await apply_reach(_sandbox(), _NO_KINDS, tick=False)
    reach = reach_in_force()

    await _sandbox().create_session(session_spec())

    assert reach_in_force() is reach


async def test_an_act_on_inputs_equal_to_the_reachs_with_every_entry_built_does_nothing() -> None:
    put_reach_in_force(None)
    reads: list[str] = []

    def declaration() -> list[str]:
        reads.append("read")
        return []

    sandbox = _sandbox()
    await apply_reach(sandbox, _kinds(one=declaration), tick=False)
    reach = reach_in_force()
    await apply_reach(sandbox, _kinds(one=declaration), tick=False)

    assert reach_in_force() is reach
    assert sandbox.applied_reaches == [reach]
    assert reads == ["read", "read"]


async def test_a_changed_input_builds_and_applies_again() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()
    await apply_reach(sandbox, _NO_KINDS, tick=False)
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=["192.0.2.0/24"])

    await apply_reach(sandbox, _NO_KINDS, tick=False)

    assert [reach.public_reach.is_list for reach in sandbox.applied_reaches] == [False, True]


async def test_a_change_of_the_internal_cidrs_alone_rewrites_a_running_internal_compute() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(NetworkSandbox(settings=SandboxSettings(internal_cidrs=["10.0.0.0/8"])))
    await apply_reach(sandbox, _NO_KINDS, tick=False)
    session = await sandbox.create_session(session_spec(network="internal"))
    sandbox._sandbox_settings_override = SandboxSettings(internal_cidrs=["172.16.0.0/12"])

    await apply_reach(sandbox, _NO_KINDS, tick=False)

    provider_ref = (await sandbox.read_session(session.id)).provider_ref
    assert provider_ref is not None
    rules = sandbox.sessions[str(provider_ref["id"])].network.rules
    targets = [rule.arguments[1] for rule in rules if rule.arguments[-1] == "ACCEPT"]
    assert "172.16.0.0/12" in targets
    assert "10.0.0.0/8" not in targets


async def test_a_change_of_the_internal_cidrs_alone_applies_nothing_where_the_provider_does_not_read_them() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(internal_cidrs=["10.0.0.0/8"])))
    assert not (await sandbox.capabilities()).internal_cidrs
    await apply_reach(sandbox, _NO_KINDS, tick=False)
    reach = reach_in_force()
    sandbox._sandbox_settings_override = SandboxSettings(internal_cidrs=["172.16.0.0/12"])

    assert await apply_reach(sandbox, _NO_KINDS, tick=False) == []

    assert sandbox.applied_reaches == [reach]
    assert reach_in_force() is reach


async def test_a_tick_before_the_first_act_does_nothing() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()

    assert await apply_reach(sandbox, _NO_KINDS, tick=True) == []

    assert sandbox.applied_reaches == []


@pytest.mark.parametrize("tick", [True, False], ids=["tick", "reload"])
async def test_an_act_applies_the_new_addresses_of_the_names_of_a_reach_whose_every_entry_built(
    names: dict[str, list[str]], tick: bool
) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=["api.example.com"])))
    kinds = _kinds(one=lambda: ["engine.example.com"])
    names.update({"api.example.com": ["198.51.100.1"], "engine.example.com": ["93.184.216.34"]})
    await apply_reach(sandbox, kinds, tick=False)
    names.update({"api.example.com": ["198.51.100.2"], "engine.example.com": ["93.184.216.35"]})

    await apply_reach(sandbox, kinds, tick=tick)

    reach = reach_in_force()
    assert reach.public_reach.addresses == (ip_network("198.51.100.2/32"),)
    assert reach.engine_host_addresses == (ip_network("93.184.216.35/32"),)
    assert sandbox.applied_reaches[1:] == [reach]


def _lookups_fail(patch: pytest.MonkeyPatch, code: int) -> None:
    def getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise socket.gaierror(code, "the lookup failed")

    patch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("code", [socket.EAI_AGAIN, socket.EAI_FAIL, socket.EAI_SYSTEM])
async def test_a_lookup_that_fails_for_the_moment_keeps_the_addresses_in_force(
    names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, code: int
) -> None:
    put_reach_in_force(None)
    allow = ["api.example.com"]
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=allow)))
    kinds = _kinds(one=lambda: ["engine.example.com"])
    names.update({"api.example.com": ["198.51.100.1"], "engine.example.com": ["93.184.216.34"]})
    await apply_reach(sandbox, kinds, tick=False)
    reach = reach_in_force()
    _lookups_fail(monkeypatch, code)
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=[*allow, "new.example.com"])

    await apply_reach(sandbox, kinds, tick=False)

    kept = reach_in_force()
    assert kept.allow_list[0] == reach.allow_list[0]
    assert kept.engine_hosts == reach.engine_hosts
    assert kept.allow_list[1].error == (
        f"TAI_SANDBOX_EGRESS_ALLOW: the lookup of new.example.com failed: [Errno {code}] the lookup failed"
    )
    assert (
        "sandbox reach: engine hosts: the lookup of engine.example.com failed, its addresses kept: "
        f"[Errno {code}] the lookup failed"
    ) in caplog.messages


@pytest.mark.parametrize("code", [socket.EAI_NONAME, socket.EAI_NODATA])
async def test_a_name_the_resolver_answers_as_gone_loses_its_addresses(
    names: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()
    kinds = _kinds(one=lambda: ["engine.example.com"])
    names["engine.example.com"] = ["93.184.216.34"]
    await apply_reach(sandbox, kinds, tick=False)
    _lookups_fail(monkeypatch, code)

    await apply_reach(sandbox, kinds, tick=True)

    [entry] = reach_in_force().engine_hosts
    assert (entry.addresses, entry.error) == ((), "engine hosts: engine.example.com does not resolve")


async def test_a_tick_builds_while_an_entry_stands_unbuilt_and_applies_the_build_that_changed_it(
    names: dict[str, list[str]],
) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()
    kinds = _kinds(one=lambda: ["engine.example.com"])
    await apply_reach(sandbox, kinds, tick=False)
    assert [entry.error is None for entry in reach_in_force().engine_hosts] == [False]

    await apply_reach(sandbox, kinds, tick=True)
    assert len(sandbox.applied_reaches) == 1

    names["engine.example.com"] = ["93.184.216.34"]
    await apply_reach(sandbox, kinds, tick=True)

    assert len(sandbox.applied_reaches) == 2
    assert [entry.error is None for entry in reach_in_force().engine_hosts] == [True]
    await sandbox.create_session(session_spec(network="none", engine_hosts=["engine.example.com"]))


async def test_a_tick_whose_build_only_reorders_a_names_answers_applies_nothing(
    names: dict[str, list[str]],
) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=["rotating.example.com", "gone.example.com"])))
    names["rotating.example.com"] = ["198.51.100.1", "198.51.100.2"]
    await apply_reach(sandbox, _NO_KINDS, tick=False)

    for answers in (["198.51.100.2", "198.51.100.1"], ["198.51.100.1", "198.51.100.2"]) * 2:
        names["rotating.example.com"] = answers
        await apply_reach(sandbox, _NO_KINDS, tick=True)

    assert len(sandbox.applied_reaches) == 1


async def test_a_kind_whose_declaration_raised_is_read_again_at_the_next_tick() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()
    answers: list[object] = [RuntimeError("no region is set"), []]

    def declaration() -> list[str]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return []

    await apply_reach(sandbox, _kinds(broken=declaration), tick=False)
    assert [entry.name for entry in reach_in_force().unread_kinds] == ["agent kind broken"]

    await apply_reach(sandbox, _kinds(broken=declaration), tick=True)

    assert reach_in_force().unread_kinds == ()


async def test_a_trigger_that_finds_a_build_in_flight_waits_for_it_and_reads_every_input_after(
    names: dict[str, list[str]],
) -> None:
    put_reach_in_force(None)
    names["engine.example.com"] = ["192.0.2.10"]
    names["arriving.example.com"] = ["192.0.2.20"]
    declared: list[str] = []
    installed: list[Mapping[str, Callable[[], object]]] = [{"moving": lambda: list(declared)}]
    sandbox = _sandbox()
    applying = asyncio.Event()
    release = asyncio.Event()
    apply = sandbox._apply_reach_policy

    async def _slow_apply(reach: ReachPolicy) -> list[str]:
        applying.set()
        await park_until(release)
        return await apply(reach)

    sandbox._apply_reach_policy = _slow_apply  # type: ignore[method-assign]
    first = asyncio.create_task(apply_reach(sandbox, lambda: installed[-1], tick=False))
    await wait_reached(applying, "the first build's apply")
    second = asyncio.create_task(apply_reach(sandbox, lambda: installed[-1], tick=False))
    await asyncio.sleep(0)
    assert not second.done()
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=["192.0.2.0/24"])
    declared.append("engine.example.com")
    installed.append({**installed[-1], "arriving": lambda: ["arriving.example.com"]})

    release.set()
    await asyncio.gather(first, second)

    assert [
        (reach.public_reach.is_list, sorted(entry.name for entry in reach.engine_hosts))
        for reach in sandbox.applied_reaches
    ] == [(False, []), (True, ["arriving.example.com", "engine.example.com"])]
    assert reach_in_force() is sandbox.applied_reaches[-1]


async def test_an_earlier_build_is_never_applied_after_a_later_one() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()
    applying = asyncio.Event()
    apply = sandbox._apply_reach_policy

    async def _slow_first(reach: ReachPolicy) -> list[str]:
        if not reach.public_reach.is_list:
            applying.set()
            for _ in range(20):
                await asyncio.sleep(0)
        return await apply(reach)

    sandbox._apply_reach_policy = _slow_first  # type: ignore[method-assign]
    earlier = asyncio.create_task(apply_reach(sandbox, _NO_KINDS, tick=False))
    await wait_reached(applying, "the earlier build's apply")
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=["192.0.2.0/24"])
    later = asyncio.create_task(apply_reach(sandbox, _NO_KINDS, tick=False))
    await asyncio.gather(earlier, later)

    assert [reach.public_reach.is_list for reach in sandbox.applied_reaches] == [False, True]
    assert reach_in_force() is sandbox.applied_reaches[-1]


def _applied_allow_lists(sandbox: FakeSandbox) -> list[list[str]]:
    return [[entry.name for entry in reach.allow_list] for reach in sandbox.applied_reaches]


async def _untaken_session(sandbox: FakeSandbox) -> str:
    """Create a session the sandbox's apply returns as untaken from now on; return its id."""
    untaken = await sandbox.create_session(session_spec())
    sandbox.untaken_rows = [untaken.id]
    return untaken.id


async def _act_whose_apply_raises(sandbox: FakeSandbox) -> None:
    """Run a reload whose apply raises, then put the sandbox's own apply back."""
    apply = sandbox._apply_reach_policy

    async def _unreadable(reach: ReachPolicy) -> list[str]:
        raise SandboxError("a record could not be read")

    sandbox._apply_reach_policy = _unreadable  # type: ignore[method-assign]
    with pytest.raises(SandboxError, match="a record could not be read"):
        await apply_reach(sandbox, _NO_KINDS, tick=False)
    sandbox._apply_reach_policy = apply  # type: ignore[method-assign]


async def _act_whose_end_raises(sandbox: FakeSandbox) -> None:
    """Run a reload whose first end of an untaken session raises; the ends after it succeed."""
    destroy = sandbox._destroy_compute
    failures = [OSError("the runtime does not answer")]

    async def _failing_once(provider_ref: Any) -> bool:
        if failures:
            raise failures.pop()
        return await destroy(provider_ref)

    sandbox._destroy_compute = _failing_once  # type: ignore[method-assign]
    with pytest.raises(SandboxActsFailedError, match="the reach's apply: 1 act"):
        await apply_reach(sandbox, _NO_KINDS, tick=False)


async def test_an_apply_that_raises_leaves_the_new_reach_in_force() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=["192.0.2.0/24"])))

    await _act_whose_apply_raises(sandbox)

    assert reach_in_force().public_reach.is_list


@pytest.mark.parametrize("tick", [False, True], ids=["reload", "tick"])
async def test_the_next_act_on_equal_inputs_applies_again_after_an_apply_that_raised(tick: bool) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=["192.0.2.0/24"])))
    await _act_whose_apply_raises(sandbox)

    await apply_reach(sandbox, _NO_KINDS, tick=tick)

    assert sandbox.applied_reaches == [reach_in_force()]


@pytest.mark.parametrize(
    ("second_act", "then", "applied"),
    [
        (_act_whose_apply_raises, "tick", [[], ["198.51.100.0/24"]]),
        (_act_whose_apply_raises, "reload back", [[], []]),
        (_act_whose_end_raises, "tick", [[], ["198.51.100.0/24"], ["198.51.100.0/24"]]),
    ],
    ids=["apply-raised-tick", "apply-raised-reload-back", "end-raised-tick"],
)
async def test_the_next_act_applies_and_ends_after_an_apply_or_an_end_that_raised_following_a_completed_act(
    second_act: Callable[[FakeSandbox], Awaitable[None]], then: str, applied: list[list[str]]
) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()
    await apply_reach(sandbox, _NO_KINDS, tick=False)
    untaken = await _untaken_session(sandbox)
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=["198.51.100.0/24"])
    await second_act(sandbox)
    if then == "reload back":
        sandbox._sandbox_settings_override = None

    ended = await apply_reach(sandbox, _NO_KINDS, tick=then == "tick")

    assert _applied_allow_lists(sandbox) == applied
    assert reach_in_force() is sandbox.applied_reaches[-1]
    assert len(ended) == 1
    assert await sandbox.session_ledger.read_row(untaken) is None


async def test_the_next_tick_applies_after_an_apply_cancelled_following_a_completed_act() -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=["192.0.2.0/24"])))
    await apply_reach(sandbox, _NO_KINDS, tick=False)
    apply = sandbox._apply_reach_policy
    applying = asyncio.Event()

    async def _parked(reach: ReachPolicy) -> list[str]:
        applying.set()
        await park_until(asyncio.Event())
        return await apply(reach)

    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=["198.51.100.0/24"])
    sandbox._apply_reach_policy = _parked  # type: ignore[method-assign]
    cancelled = asyncio.create_task(apply_reach(sandbox, _NO_KINDS, tick=False))
    await wait_reached(applying, "the second build's apply")
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    sandbox._apply_reach_policy = apply  # type: ignore[method-assign]

    await apply_reach(sandbox, _NO_KINDS, tick=True)

    assert _applied_allow_lists(sandbox) == [["192.0.2.0/24"], ["198.51.100.0/24"]]
    assert reach_in_force() is sandbox.applied_reaches[-1]


async def test_the_next_tick_applies_again_after_an_end_of_an_untaken_session_failed() -> None:
    sandbox = _sandbox()
    untaken = await _untaken_session(sandbox)
    await _act_whose_end_raises(sandbox)

    assert len(await apply_reach(sandbox, _NO_KINDS, tick=True)) == 1

    assert len(sandbox.applied_reaches) == 2
    assert await sandbox.session_ledger.read_row(untaken) is None


# --- the sessions whose compute did not take the reach -----------------------


async def test_each_running_session_the_apply_returns_is_ended_by_its_durability(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sandbox = _sandbox()
    kept = await sandbox.create_session(session_spec(durability="persistent", workspace_key="ws-kept"))
    gone = await sandbox.create_session(session_spec(workspace_key="ws-gone"))
    untouched = await sandbox.create_session(session_spec(workspace_key="ws-untouched"))
    sandbox.untaken_rows = [kept.id, gone.id]

    with caplog.at_level(logging.ERROR):
        ended = await apply_reach(sandbox, _NO_KINDS, tick=False)

    assert (await sandbox.read_session(kept.id)).state == "asleep"
    assert await sandbox.session_ledger.read_row(gone.id) is None
    assert (await sandbox.read_session(untouched.id)).state == "running"
    assert ended == [
        f"ended the session {row_id}: its compute did not take the reach in force" for row_id in (kept.id, gone.id)
    ]
    assert [record.getMessage() for record in caplog.records] == [f"sandbox reach: {text}" for text in ended]


async def test_an_asleep_row_or_one_gone_the_apply_returns_is_left() -> None:
    sandbox = _sandbox()
    asleep = await sandbox.create_session(session_spec(durability="persistent"))
    await sandbox.sleep_session(asleep.id)
    acts = list(sandbox.acts)
    sandbox.untaken_rows = [asleep.id, "sbx-gone"]

    assert await apply_reach(sandbox, _NO_KINDS, tick=False) == []

    assert sandbox.acts == acts
    assert (await sandbox.read_session(asleep.id)).state == "asleep"


async def test_a_create_in_flight_is_waited_on_and_its_running_session_ended() -> None:
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(prepare_poll_seconds=0.01)))
    running = await sandbox.create_session(session_spec())
    row = await sandbox.read_session(running.id)
    creating = replace(row, state="creating")
    reads = [creating, creating, row]

    async def _read_row(row_id: str) -> SessionRow | None:
        return reads.pop(0) if reads else await read_row(row_id)

    async def _in_flight(row_id: str) -> bool:
        return True

    read_row = sandbox.session_ledger.read_row
    sandbox.session_ledger.read_row = _read_row  # type: ignore[method-assign]
    sandbox.session_ledger.create_in_flight = _in_flight  # type: ignore[method-assign]
    sandbox.untaken_rows = [running.id]

    assert len(await apply_reach(sandbox, _NO_KINDS, tick=False)) == 1
    assert await read_row(running.id) is None


async def test_a_create_whose_claim_lapsed_is_left_to_the_recovery() -> None:
    sandbox = _sandbox()
    running = await sandbox.create_session(session_spec())
    creating = replace(await sandbox.read_session(running.id), state="creating")

    async def _read_row(row_id: str) -> SessionRow | None:
        return creating

    async def _in_flight(row_id: str) -> bool:
        return False

    sandbox.session_ledger.read_row = _read_row  # type: ignore[method-assign]
    sandbox.session_ledger.create_in_flight = _in_flight  # type: ignore[method-assign]
    sandbox.untaken_rows = [running.id]

    assert await apply_reach(sandbox, _NO_KINDS, tick=False) == []
    assert sandbox.objects_of("ws")


async def test_every_returned_session_is_acted_on_and_the_failed_ends_raised_together() -> None:
    sandbox = _sandbox()
    first = await sandbox.create_session(session_spec(workspace_key="ws-1"))
    second = await sandbox.create_session(session_spec(workspace_key="ws-2"))
    destroy = sandbox._destroy_compute

    async def _failing_first(provider_ref: Any) -> bool:
        if provider_ref == (await sandbox.read_session(first.id)).provider_ref:
            raise OSError("the runtime does not answer")
        return await destroy(provider_ref)

    sandbox._destroy_compute = _failing_first  # type: ignore[method-assign]
    sandbox.untaken_rows = [first.id, second.id]

    with pytest.raises(SandboxActsFailedError, match="the reach's apply: 1 act"):
        await apply_reach(sandbox, _NO_KINDS, tick=False)

    assert await sandbox.session_ledger.read_row(second.id) is None


# --- the log of an entry -----------------------------------------------------


async def test_an_entry_is_logged_once_when_it_stops_building_and_once_when_it_builds(
    names: dict[str, list[str]], caplog: pytest.LogCaptureFixture
) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox()
    kinds = _kinds(one=lambda: ["engine.example.com"])

    with caplog.at_level(logging.INFO, logger="tai42_kit.sandbox.reach_in_force"):
        await apply_reach(sandbox, kinds, tick=False)
        await apply_reach(sandbox, kinds, tick=True)
        names["engine.example.com"] = ["93.184.216.34"]
        await apply_reach(sandbox, kinds, tick=True)
        await apply_reach(sandbox, kinds, tick=True)

    assert [record.getMessage() for record in caplog.records] == [
        "sandbox reach: an entry did not build: engine hosts: engine.example.com does not resolve",
        "sandbox reach: the engine-host entry engine.example.com builds now",
    ]


async def test_an_entry_no_build_holds_any_more_is_logged_once_as_gone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    put_reach_in_force(None)
    sandbox = _sandbox(FakeSandbox(settings=SandboxSettings(egress_allow=["10.0.0.0/8"])))
    await apply_reach(sandbox, _NO_KINDS, tick=False)
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=[])
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="tai42_kit.sandbox.reach_in_force"):
        await apply_reach(sandbox, _NO_KINDS, tick=False)

    assert [record.getMessage() for record in caplog.records] == [
        "sandbox reach: the allow-list entry 10.0.0.0/8 is no longer an entry"
    ]
