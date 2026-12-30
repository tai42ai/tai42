"""The prepared environments: prepared once under its claim, a hit moving its last use, the retention."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from ipaddress import ip_network
from typing import cast

import pytest
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    PreparedEnvironmentRef,
    ProviderCapabilities,
    SandboxActsFailedError,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxRefusedError,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import ManagedSandbox, ReadyEnvironment
from tai42_kit.sandbox.claims import Claim, ClaimLostError
from tai42_kit.sandbox.conformance_harness import (
    delayed,
    followed_by,
    held,
    overridden_settings,
    preceded_by,
    raising,
    raising_on,
    raising_once_done,
    renewed_after,
    unanswered,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.environment_ledger import EnvironmentRow, EnvironmentUse, EnvironmentUseOutcome
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.sandbox.reach_in_force import put_reach_in_force
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, wait_reached

from .fakes import FakeSandbox, NetworkSandbox, session_spec
from .replaced_method import replace_method, sent_twice_once
from .slowed_call import slowed_call


def _env(tag: str) -> PreparedEnvironment:
    return PreparedEnvironment(image=f"img:{tag}", home_path="/home/user")


def _sandbox() -> FakeSandbox:
    return with_permissive_policy(FakeSandbox())


async def _rows(sandbox: ManagedSandbox) -> list[EnvironmentRow]:
    return await sandbox.environment_ledger.list_rows()


def _past_the_retention(sandbox: FakeSandbox) -> None:
    sandbox.clock += timedelta(seconds=sandbox.sandbox_settings().prepared_environment_retention_seconds * 2)


async def _lapse(sandbox: FakeSandbox, cache_key: str) -> None:
    """Lapse the claim on ``cache_key`` as though its holder had stopped."""
    async with sandbox._store.client() as redis:
        await cast("Awaitable[int]", redis.hset(sandbox._store.key("env", cache_key), "claim_until", "0"))


async def _take_over(sandbox: FakeSandbox, cache_key: str) -> Claim:
    """Another worker's claim on ``cache_key``, taken as though its holder's had lapsed."""
    await _lapse(sandbox, cache_key)
    taker = Claim.new(60)
    assert await sandbox.environment_ledger.take_free(cache_key, taker)
    return taker


# -- the prepare -------------------------------------------------------------


async def test_a_second_prepare_of_one_definition_is_a_hit_with_no_work() -> None:
    sandbox = _sandbox()
    first = await sandbox.prepare_environment(_env("a"))
    assert await sandbox.prepare_environment(_env("a")) == first
    assert sandbox.prepare_calls == 1
    assert await sandbox.list_prepared_environments() == [first]


async def test_the_row_of_a_prepared_environment_keeps_what_its_prepare_made() -> None:
    sandbox = _sandbox()
    assert await sandbox.prepare_environment(_env("a")) == PreparedEnvironmentRef(cache_key=_env("a").cache_key)
    [row] = await _rows(sandbox)
    assert (row.state, row.environment) == (
        "ready",
        ReadyEnvironment(mount="/opt/fake-env-0", provider_ref={"environment": "fake-env-0"}),
    )


async def test_a_prepare_that_meets_another_s_waits_and_returns_its_ref() -> None:
    sandbox = _sandbox()
    peer = with_permissive_policy(sandbox.peer())
    with (
        overridden_settings(sandbox, prepare_poll_seconds=0.01),
        overridden_settings(peer, prepare_poll_seconds=0.01),
        wrapped_primitive(sandbox, "_prepare_environment", delayed(0.1)),
        wrapped_primitive(peer, "_prepare_environment", delayed(0.1)),
    ):
        refs = await asyncio.gather(sandbox.prepare_environment(_env("a")), peer.prepare_environment(_env("a")))
    assert refs[0] == refs[1]
    assert sandbox.prepare_calls + peer.prepare_calls == 1


async def test_a_prepare_of_a_key_whose_claim_lapsed_prepares_it() -> None:
    sandbox = _sandbox()
    cache_key = _env("a").cache_key
    await sandbox.environment_ledger.take_free(cache_key, Claim.new(0.05))
    await asyncio.sleep(0.15)
    assert (await sandbox.prepare_environment(_env("a"))).cache_key == cache_key
    assert sandbox.prepare_calls == 1


async def test_a_ready_environment_whose_object_is_gone_is_prepared_again_under_the_same_name() -> None:
    sandbox = _sandbox()
    first = await sandbox.prepare_environment(_env("gone"))
    del sandbox.prepared[first.cache_key]
    assert await sandbox.prepare_environment(_env("gone")) == first
    assert sandbox.prepare_calls == 2
    assert first.cache_key in sandbox.prepared
    [row] = await _rows(sandbox)
    assert (row.state, row.claim) == ("ready", None)


async def test_two_prepares_that_find_one_object_gone_share_one_prepare() -> None:
    sandbox = _sandbox()
    peer = with_permissive_policy(sandbox.peer())
    first = await sandbox.prepare_environment(_env("gone"))
    del sandbox.prepared[first.cache_key]
    with (
        overridden_settings(sandbox, prepare_poll_seconds=0.01),
        overridden_settings(peer, prepare_poll_seconds=0.01),
        wrapped_primitive(sandbox, "_prepare_environment", delayed(0.1)),
        wrapped_primitive(peer, "_prepare_environment", delayed(0.1)),
    ):
        refs = await asyncio.gather(sandbox.prepare_environment(_env("gone")), peer.prepare_environment(_env("gone")))
    assert refs == [first, first]
    assert sandbox.prepare_calls + peer.prepare_calls == 2


async def test_a_gone_environment_whose_definition_the_reach_now_refuses_keeps_its_row_and_is_not_prepared() -> None:
    sandbox = with_permissive_policy(_ImageSandbox())
    definition = _packaged("listed", pip=["httpx"])
    ref = await sandbox.prepare_environment(definition)
    before = sandbox.prepare_calls
    del sandbox.prepared[ref.cache_key]
    _reach_with_a_list()
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.prepare_environment(definition)
    [row] = await _rows(sandbox)
    assert (row.state, sandbox.prepare_calls) == ("ready", before)


async def test_a_prepare_that_raises_after_its_claim_removes_its_row_and_raises_its_error() -> None:
    sandbox = _sandbox()
    failure = SandboxError("build failed")
    with wrapped_primitive(sandbox, "_prepare_environment", raising(failure)), pytest.raises(SandboxError) as raised:
        await sandbox.prepare_environment(_env("b"))
    assert raised.value is failure
    assert await _rows(sandbox) == []
    assert (await sandbox.prepare_environment(_env("b"))).cache_key == _env("b").cache_key


async def test_a_prepare_cancelled_while_it_builds_removes_its_row() -> None:
    sandbox = _sandbox()
    building = asyncio.Event()

    with wrapped_primitive(sandbox, "_prepare_environment", unanswered(building)):
        preparing = asyncio.create_task(sandbox.prepare_environment(_env("cut")))
        await wait_reached(building, "the build")
        preparing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preparing
    assert await _rows(sandbox) == []


@in_virtual_time
async def test_a_prepare_cancelled_while_its_take_lands_frees_the_key_and_the_next_prepare_starts_at_once() -> None:
    sandbox = _sandbox()
    reached, go_on = asyncio.Event(), asyncio.Event()
    with pytest.MonkeyPatch.context() as patch:
        replace_method(patch, sandbox.environment_ledger, "take_free", held(reached, go_on, done=True))
        preparing = asyncio.create_task(sandbox.prepare_environment(_env("cut")))
        await wait_reached(reached, "the take")
        preparing.cancel()
        await asyncio.sleep(0)
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await preparing
    assert await _rows(sandbox) == []
    asked_at = asyncio.get_running_loop().time()
    await sandbox.prepare_environment(_env("cut"))
    assert asyncio.get_running_loop().time() == asked_at
    assert sandbox.prepare_calls == 1


async def test_a_prepare_whose_landed_take_loses_its_answer_frees_the_key_and_raises() -> None:
    sandbox = _sandbox()
    failure = SandboxError("no reply")
    with pytest.MonkeyPatch.context() as patch:
        replace_method(patch, sandbox.environment_ledger, "take_free", raising_once_done(failure))
        with pytest.raises(SandboxError) as raised:
            await sandbox.prepare_environment(_env("lost"))
    assert raised.value is failure
    assert await _rows(sandbox) == []


async def test_a_prepare_whose_take_was_sent_twice_takes_the_key_again() -> None:
    sandbox = _sandbox()
    with overridden_settings(sandbox, prepare_poll_seconds=0.01), pytest.MonkeyPatch.context() as patch:
        replace_method(patch, sandbox.environment_ledger, "take_free", sent_twice_once)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await sandbox.prepare_environment(_env("twice"))
    assert sandbox.prepare_calls == 1


async def test_a_prepare_cancelled_during_its_ready_write_leaves_the_environment_ready() -> None:
    sandbox = _sandbox()
    with pytest.MonkeyPatch.context() as patch:
        writing = slowed_call(patch, sandbox.environment_ledger, "write_ready")
        preparing = asyncio.create_task(sandbox.prepare_environment(_env("cut")))
        await wait_reached(writing, "the prepare's ready write")
        preparing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preparing

    [ready] = await sandbox.list_prepared_environments()
    assert ready.cache_key == _env("cut").cache_key
    assert ready.cache_key in sandbox.prepared


async def test_a_prepare_whose_claim_another_took_raises_and_leaves_the_key_to_its_new_holder() -> None:
    sandbox = _sandbox()
    cache_key = _env("lost").cache_key
    takers: list[Claim] = []

    async def taken_meanwhile() -> None:
        takers.append(await _take_over(sandbox, cache_key))

    with (
        wrapped_primitive(sandbox, "_prepare_environment", followed_by(taken_meanwhile)),
        pytest.raises(ClaimLostError, match=r"the claim of the prepare of .* was lost before its release"),
    ):
        await sandbox.prepare_environment(_env("lost"))

    [row] = await _rows(sandbox)
    assert (row.state, row.claim) == ("preparing", takers[0].token)
    assert cache_key in sandbox.prepared


async def test_the_renewal_a_prepare_hands_its_primitive_renews_the_prepare_s_claim() -> None:
    sandbox = _sandbox()
    row_key = sandbox._store.key("env", _env("renewed").cache_key)

    async def _lapse_the_claim() -> None:
        async with sandbox._store.client() as redis:
            await cast("Awaitable[int]", redis.hset(row_key, "claim_until", "0"))

    async def _claim_until() -> None:
        async with sandbox._store.client() as redis:
            claim_untils.append(await cast("Awaitable[str | None]", redis.hget(row_key, "claim_until")))

    claim_untils: list[str | None] = []
    with wrapped_primitive(
        sandbox,
        "_prepare_environment",
        lambda original: followed_by(_claim_until)(renewed_after(_lapse_the_claim)(original)),
    ):
        await sandbox.prepare_environment(_env("renewed"))

    [claim_until] = claim_untils
    assert claim_until is not None
    assert int(claim_until) > 0


async def test_a_prepare_whose_claim_another_took_stops_at_its_primitive_s_renewal() -> None:
    sandbox = _sandbox()
    cache_key = _env("taken").cache_key
    takers: list[Claim] = []

    async def _taken_by_another() -> None:
        takers.append(await _take_over(sandbox, cache_key))

    with (
        wrapped_primitive(sandbox, "_prepare_environment", renewed_after(_taken_by_another)),
        pytest.raises(ClaimLostError, match=r"^the claim of the prepare of .* was lost at its renewal$"),
    ):
        await sandbox.prepare_environment(_env("taken"))

    [row] = await _rows(sandbox)
    assert (row.state, row.claim) == ("preparing", takers[0].token)
    assert sandbox.prepared == {}


def _packaged(tag: str, **packages: list[str]) -> PreparedEnvironment:
    return PreparedEnvironment(
        base_image=f"base:{tag}", packages=PreparedEnvironmentPackages(**packages), home_path="/home/user"
    )


class _VolumeSandbox(FakeSandbox):
    """A provider of the volume form, honouring neither apt packages nor a custom image."""

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"environment": SandboxEnvironmentCapability(form="volume")})


class _ImageSandbox(FakeSandbox):
    """A provider of the image form, honouring apt packages and a custom image."""

    @property
    def facets(self) -> ProviderCapabilities:
        environment = SandboxEnvironmentCapability(form="image", apt=True, custom_image=True)
        return super().facets.model_copy(update={"environment": environment})


@pytest.mark.parametrize(
    ("definition", "refusal"),
    [
        (
            _packaged("apt", apt=["git"]),
            "this provider materialises a cached volume and cannot install apt packages; the base image carries them",
        ),
        (
            PreparedEnvironment(image="img:own", home_path="/home/user"),
            "this provider runs the platform's images; a custom image is not a facet it can honour",
        ),
    ],
    ids=["apt", "custom-image"],
)
async def test_a_definition_the_provider_s_form_does_not_honour_is_refused_before_anything_is_written(
    definition: PreparedEnvironment, refusal: str
) -> None:
    sandbox = with_permissive_policy(_VolumeSandbox())
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await sandbox.prepare_environment(definition)
    assert str(refused.value) == refusal
    assert (await _rows(sandbox), sandbox.prepare_calls) == ([], 0)


@pytest.mark.parametrize(
    ("provider", "definition"),
    [
        (_VolumeSandbox, _packaged("pip", pip=["httpx"], npm=["left-pad"])),
        (_ImageSandbox, _packaged("apt", apt=["git"], pip=["httpx"])),
    ],
    ids=["volume", "image"],
)
async def test_a_form_that_honours_a_definition_prepares_it(
    provider: type[FakeSandbox], definition: PreparedEnvironment
) -> None:
    sandbox = with_permissive_policy(provider())
    assert (await sandbox.prepare_environment(definition)).cache_key == definition.cache_key
    assert sandbox.prepare_calls == 1


def _reach_with_a_list() -> None:
    built = ReachEntry("192.0.2.0/24", (ip_network("192.0.2.0/24"),))
    put_reach_in_force(ReachPolicy(allow_list=(built,), engine_hosts=(), unread_kinds=()))


def _reach_with_an_unbuilt_entry() -> None:
    unbuilt = ReachEntry("index.example.test", error="index.example.test did not resolve")
    put_reach_in_force(ReachPolicy(allow_list=(unbuilt,), engine_hosts=(), unread_kinds=()))


class _ListedImageSandbox(_ImageSandbox):
    """A provider of the image form that enforces an allow-list."""

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"egress_allow_list": True})


@pytest.mark.parametrize(
    ("provider", "packages"),
    [
        (NetworkSandbox, {"pip": ["httpx"]}),
        (NetworkSandbox, {"npm": ["left-pad"]}),
        (_ListedImageSandbox, {"apt": ["git"]}),
    ],
    ids=["pip", "npm", "apt"],
)
async def test_a_prepare_fetching_packages_is_refused_before_any_write_while_an_entry_of_the_list_did_not_build(
    provider: type[FakeSandbox], packages: dict[str, list[str]]
) -> None:
    sandbox = with_permissive_policy(provider())
    _reach_with_an_unbuilt_entry()
    with pytest.raises(SandboxRefusedError) as refused:
        await sandbox.prepare_environment(_packaged("refused", **packages))
    assert str(refused.value) == "the network is not available: index.example.test did not resolve"
    assert (await _rows(sandbox), sandbox.prepare_calls) == ([], 0)


@pytest.mark.parametrize(
    ("provider", "packages"),
    [(FakeSandbox, {"pip": ["httpx"]}), (FakeSandbox, {"npm": ["left-pad"]}), (_ImageSandbox, {"apt": ["git"]})],
    ids=["pip", "npm", "apt"],
)
async def test_a_prepare_fetching_packages_under_a_list_the_provider_cannot_enforce_is_refused_and_builds_nothing(
    provider: type[FakeSandbox], packages: dict[str, list[str]]
) -> None:
    sandbox = with_permissive_policy(provider())
    _reach_with_a_list()
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await sandbox.prepare_environment(_packaged("unenforced", **packages))
    assert str(refused.value) == "this provider cannot enforce an egress allow-list"
    assert (await _rows(sandbox), sandbox.prepare_calls) == ([], 0)


async def test_a_prepare_fetching_nothing_goes_on_under_a_list_the_provider_cannot_enforce() -> None:
    sandbox = _sandbox()
    _reach_with_a_list()
    for definition in (_env("image"), _packaged("bare")):
        assert (await sandbox.prepare_environment(definition)).cache_key == definition.cache_key


async def test_a_prepare_fetching_packages_goes_on_under_a_list_the_provider_enforces() -> None:
    sandbox = with_permissive_policy(NetworkSandbox())
    _reach_with_a_list()
    await sandbox.prepare_environment(_packaged("enforced", pip=["httpx"]))
    assert sandbox.prepare_calls == 1


async def test_a_prepare_after_a_lapsed_claim_is_refused_while_an_entry_did_not_build_and_writes_nothing() -> None:
    sandbox = with_permissive_policy(NetworkSandbox())
    definition = _packaged("lapsed", pip=["httpx"])
    stopped = Claim.new(0.05)
    assert await sandbox.environment_ledger.take_free(definition.cache_key, stopped)
    await asyncio.sleep(0.15)
    [before] = await _rows(sandbox)
    _reach_with_an_unbuilt_entry()
    with pytest.raises(SandboxRefusedError, match="the network is not available"):
        await sandbox.prepare_environment(definition)
    assert await _rows(sandbox) == [before]


async def test_a_prepare_fetching_nothing_goes_on_under_a_list_with_an_unbuilt_entry() -> None:
    sandbox = _sandbox()
    _reach_with_an_unbuilt_entry()
    for definition in (_env("image"), _packaged("bare")):
        assert (await sandbox.prepare_environment(definition)).cache_key == definition.cache_key
    assert sandbox.prepare_calls == 2


async def test_a_ready_environment_is_a_hit_under_a_list_with_an_unbuilt_entry() -> None:
    sandbox = _sandbox()
    definition = _packaged("ready", pip=["httpx"])
    ready = await sandbox.prepare_environment(definition)
    _reach_with_an_unbuilt_entry()
    assert await sandbox.prepare_environment(definition) == ready
    assert sandbox.prepare_calls == 1


async def test_a_prepare_that_meets_a_removal_waits_and_then_prepares_the_key_anew() -> None:
    sandbox = _sandbox()
    ref = await sandbox.prepare_environment(_env("removed"))
    _past_the_retention(sandbox)
    reached, released = asyncio.Event(), asyncio.Event()
    with (
        overridden_settings(sandbox, prepare_poll_seconds=0.01),
        wrapped_primitive(sandbox, "_remove_environment", held(reached, released, done=True)),
    ):
        removal = asyncio.ensure_future(sandbox.remove_expired_prepared_environments())
        await wait_reached(reached, "the removal of the environment")
        opener = asyncio.ensure_future(sandbox.prepare_environment(_env("removed")))
        await asyncio.sleep(0.05)
        assert not opener.done()
        released.set()
        assert await removal == [ref.cache_key]
        assert await opener == ref
    assert sandbox.prepare_calls == 2
    assert list(sandbox.prepared) == [ref.cache_key]


type _Use = Callable[[str], Awaitable[EnvironmentUse]]


def _after_a_claimed_use(end: Callable[[], Awaitable[object]]) -> Callable[[_Use], _Use]:
    """A wrap of the ledger's use that runs ``end`` once, after the first use that read a live claim."""
    pending = [end]

    def _wrap(original: _Use) -> _Use:
        async def _use(cache_key: str) -> EnvironmentUse:
            used = await original(cache_key)
            if used.outcome is EnvironmentUseOutcome.CLAIMED and pending:
                await pending.pop()()
            return used

        return _use

    return _wrap


async def test_a_prepare_that_meets_a_live_preparer_under_a_list_with_an_unbuilt_entry_waits_for_its_environment() -> (
    None
):
    sandbox = _sandbox()
    definition = _packaged("waited", pip=["httpx"])
    reached, released = asyncio.Event(), asyncio.Event()
    with (
        overridden_settings(sandbox, prepare_poll_seconds=0.01),
        wrapped_primitive(sandbox, "_prepare_environment", held(reached, released)),
        pytest.MonkeyPatch.context() as patch,
    ):
        preparer = asyncio.ensure_future(sandbox.prepare_environment(definition))
        await wait_reached(reached, "the first prepare")
        _reach_with_an_unbuilt_entry()

        async def the_preparer_ends() -> None:
            released.set()
            await preparer

        replace_method(patch, sandbox.environment_ledger, "use", _after_a_claimed_use(the_preparer_ends))
        assert await sandbox.prepare_environment(definition) == await preparer
    assert sandbox.prepare_calls == 1


async def test_a_packaged_prepare_that_read_a_removal_s_claim_is_refused_once_it_ended_while_an_entry_is_unbuilt() -> (
    None
):
    sandbox = with_permissive_policy(NetworkSandbox())
    definition = _packaged("removed", pip=["httpx"])
    await sandbox.prepare_environment(definition)
    _past_the_retention(sandbox)
    reached, released = asyncio.Event(), asyncio.Event()
    with (
        overridden_settings(sandbox, prepare_poll_seconds=0.01),
        wrapped_primitive(sandbox, "_remove_environment", held(reached, released, done=True)),
        pytest.MonkeyPatch.context() as patch,
    ):
        removal = asyncio.ensure_future(sandbox.remove_expired_prepared_environments())
        await wait_reached(reached, "the removal of the environment")
        _reach_with_an_unbuilt_entry()

        async def the_removal_ends() -> None:
            released.set()
            assert await removal == [definition.cache_key]

        replace_method(patch, sandbox.environment_ledger, "use", _after_a_claimed_use(the_removal_ends))
        with pytest.raises(SandboxRefusedError) as refused:
            await sandbox.prepare_environment(definition)
    assert str(refused.value) == "the network is not available: index.example.test did not resolve"
    assert (await _rows(sandbox), sandbox.prepare_calls, sandbox.prepared) == ([], 1, {})


async def test_a_packaged_prepare_that_read_a_live_claim_is_refused_once_it_lapsed_while_an_entry_did_not_build() -> (
    None
):
    sandbox = with_permissive_policy(NetworkSandbox())
    definition = _packaged("stopped", pip=["httpx"])
    stopped = Claim.new(60)
    assert await sandbox.environment_ledger.take_free(definition.cache_key, stopped)
    _reach_with_an_unbuilt_entry()
    with overridden_settings(sandbox, prepare_poll_seconds=0.01), pytest.MonkeyPatch.context() as patch:
        replace_method(
            patch,
            sandbox.environment_ledger,
            "use",
            _after_a_claimed_use(lambda: _lapse(sandbox, definition.cache_key)),
        )
        with pytest.raises(SandboxRefusedError, match="the network is not available"):
            await sandbox.prepare_environment(definition)
    [row] = await _rows(sandbox)
    assert (row.state, row.claim, sandbox.prepare_calls) == ("preparing", stopped.token, 0)


# -- the retention -----------------------------------------------------------


async def test_the_retention_removes_an_unused_environment_and_keeps_one_a_row_names() -> None:
    sandbox = _sandbox()
    named = await sandbox.prepare_environment(_env("named"))
    unused = await sandbox.prepare_environment(_env("unused"))
    session = await sandbox.create_session(
        session_spec(image=None, prepared_environment=named, workspace_key="w", durability="persistent")
    )
    await sandbox.session_ledger.write_asleep(await sandbox.read_session(session.id), cause="sleep")
    _past_the_retention(sandbox)

    assert await sandbox.remove_expired_prepared_environments() == [unused.cache_key]
    assert await sandbox.list_prepared_environments() == [named]
    assert list(sandbox.prepared) == [named.cache_key]
    assert [row.cache_key for row in await _rows(sandbox)] == [named.cache_key]


async def test_a_create_naming_a_prepared_environment_keeps_it_from_the_retention() -> None:
    sandbox = _sandbox()
    ref = await sandbox.prepare_environment(_env("used"))
    retention = sandbox.sandbox_settings().prepared_environment_retention_seconds
    sandbox.clock += timedelta(seconds=retention - 1)
    session = await sandbox.create_session(session_spec(image=None, prepared_environment=ref))
    row = await sandbox.session_ledger.read_row(session.id)
    assert row is not None
    await sandbox.session_ledger.remove_ended(row, disks_removed=False)
    sandbox.clock += timedelta(seconds=retention - 1)

    assert await sandbox.remove_expired_prepared_environments() == []


async def test_an_environment_used_since_the_retention_read_it_is_kept() -> None:
    sandbox = _sandbox()
    used = await sandbox.prepare_environment(_env("used"))
    _past_the_retention(sandbox)

    async def used_before_the_take() -> None:
        assert await sandbox.prepare_environment(_env("used")) == used

    with pytest.MonkeyPatch.context() as patch:
        replace_method(patch, sandbox.environment_ledger, "take_unused", preceded_by(used_before_the_take))
        assert await sandbox.remove_expired_prepared_environments() == []

    assert await sandbox.list_prepared_environments() == [used]
    assert used.cache_key in sandbox.prepared


@in_virtual_time
async def test_the_retention_s_claim_is_renewed_while_a_slow_removal_runs() -> None:
    sandbox = _sandbox()
    slow = await sandbox.prepare_environment(_env("slow"))
    _past_the_retention(sandbox)

    with (
        overridden_settings(sandbox, create_timeout_seconds=0.15),
        wrapped_primitive(sandbox, "_remove_environment", delayed(0.5)),
    ):
        removal = asyncio.create_task(sandbox.remove_expired_prepared_environments())
        await asyncio.sleep(0.4)
        assert not await sandbox.environment_ledger.take_free(slow.cache_key, Claim.new(60))
        assert await removal == [slow.cache_key]
    assert await _rows(sandbox) == []


async def test_a_removal_that_raises_is_raised_once_the_others_are_done_and_its_row_is_gone() -> None:
    sandbox = _sandbox()
    for tag in ("a", "b", "c"):
        await sandbox.prepare_environment(_env(tag))
    failing, *others = await sandbox.list_prepared_environments()
    failure = SandboxError("removal failed")

    _past_the_retention(sandbox)
    with (
        wrapped_primitive(sandbox, "_remove_environment", raising_on(failing.cache_key, failure)),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.remove_expired_prepared_environments()

    assert raised.value.exceptions == (failure,)
    assert failure.__notes__ == [f"the act that failed: the retention's removal of {failing.cache_key}"]
    assert raised.value.__notes__ == [f"made: {ref.cache_key}" for ref in others]
    assert await _rows(sandbox) == []
    assert list(sandbox.prepared) == [failing.cache_key]

    await sandbox.recover_orphans()
    assert sandbox.prepared == {}


async def test_a_removal_cancelled_while_it_runs_removes_the_row() -> None:
    sandbox = _sandbox()
    await sandbox.prepare_environment(_env("cut"))
    _past_the_retention(sandbox)
    removing = asyncio.Event()

    with wrapped_primitive(sandbox, "_remove_environment", unanswered(removing)):
        retention = asyncio.create_task(sandbox.remove_expired_prepared_environments())
        await wait_reached(removing, "the removal")
        retention.cancel()
        with pytest.raises(asyncio.CancelledError):
            await retention
    assert await _rows(sandbox) == []


async def test_a_removal_whose_claim_another_took_raises_and_leaves_the_row_to_its_new_holder() -> None:
    sandbox = _sandbox()
    ref = await sandbox.prepare_environment(_env("lost"))
    _past_the_retention(sandbox)
    takers: list[Claim] = []

    async def taken_meanwhile() -> None:
        takers.append(await _take_over(sandbox, ref.cache_key))

    with (
        wrapped_primitive(sandbox, "_remove_environment", followed_by(taken_meanwhile)),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.remove_expired_prepared_environments()

    assert [type(error) for error in raised.value.exceptions] == [ClaimLostError]
    [row] = await _rows(sandbox)
    assert (row.cache_key, row.claim) == (ref.cache_key, takers[0].token)


class _RemovalLackingSandbox(FakeSandbox):
    """A provider that prepares environments and lacks their removal."""

    _remove_environment = ManagedSandbox._remove_environment


async def test_the_retention_on_a_provider_lacking_the_removal_names_what_it_lacks() -> None:
    sandbox = with_permissive_policy(_RemovalLackingSandbox())
    await sandbox.prepare_environment(_env("a"))
    _past_the_retention(sandbox)

    with pytest.raises(SandboxActsFailedError) as raised:
        await sandbox.remove_expired_prepared_environments()
    assert [str(error) for error in raised.value.exceptions] == [
        "the removal of a prepared environment: not supported by _RemovalLackingSandbox"
    ]
