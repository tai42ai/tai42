"""The door of a run that waits on a chained call: how long the store keeps it, where it is found, and the frame the run
goes on in."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.access_control import acting_identity, caller_may_read_secrets
from tai42_contract.interactions import (
    CallerAskLanding,
    DeliveryAddress,
    RunDoor,
    RunFollowUp,
    RunIdentityUnboundError,
    current_caller_ask_landing,
    current_follow_up,
    drive_is_redelivered,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import RunDelivery, get_run_delivery, get_run_delivery_id, run_delivery
from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import capture_fire_identity, get_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, CallerIdentity
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.interactions import InteractionStore, continuation_frame
from tai42_skeleton.interactions import waiter_frame as waiter_frame_module
from tai42_skeleton.interactions.waiter_frame import door_frame, waiter_frame
from tai42_skeleton.tools.stage_frames import current_record_frames

from .._fakes.access_control_gate import set_access_control

_KEY = "tai42:chained-park:w1"
_LANDS = CallerAskLanding(can_land=True, label="chat")
_WAKER = CallerIdentity(user_id="waker-key", principal="waker", is_admin=True, key_fingerprint="fp-w")


def _about(person: str) -> SubjectCandidates:
    return SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": person})


def _door(run: str = "rd-1", person: str = "pA") -> RunDoor:
    return RunDoor(
        run_delivery_id=run,
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        identity=None,
        fingerprint=None,
        deferred_binding=None,
        state_context=StateContext(door="api:conversations-messages", candidates=_about(person), thread=None),
        caller_ask_landing=_LANDS,
        record_frames=(RecordFrame(kind="presets", name="summary"),),
        follow_up=RunFollowUp(tool="next", context={"to": "there"}, run_delivery_id=run),
    )


def _keys(store: InteractionStore, person: str = "pA") -> list[str]:
    return [
        store.waiter_door_key(_KEY),
        store.run_parks_key("rd-1"),
        store.subject_parks_key("agent", "a", "person", person),
        store.subject_scopes_key("person", person),
    ]


async def test_a_door_is_found_by_its_run_and_its_subject_as_long_as_it_is_kept(fake_redis) -> None:
    store = InteractionStore("w:")

    await store.add_waiter_door(fake_redis, _KEY, _door(), 100)

    assert await store.read_waiter_door(fake_redis, _KEY) == _door()
    assert await store.run_members(fake_redis, "rd-1") == [_KEY]
    assert await fake_redis.smembers(store.subject_parks_key("agent", "a", "person", "pA")) == {_KEY}
    assert [await fake_redis.ttl(key) for key in _keys(store)] == [100] * 4


async def test_the_door_first_kept_stays_and_its_life_only_grows(fake_redis) -> None:
    store = InteractionStore("w:")
    await store.add_waiter_door(fake_redis, _KEY, _door(), 100)

    await store.add_waiter_door(fake_redis, _KEY, _door("rd-2"), 50)
    await store.extend_waiter_door(fake_redis, _KEY, 20)
    assert [await fake_redis.ttl(key) for key in _keys(store)] == [100] * 4
    await store.extend_waiter_door(fake_redis, _KEY, 300)

    assert await store.read_waiter_door(fake_redis, _KEY) == _door()
    assert [await fake_redis.ttl(key) for key in _keys(store)] == [300] * 4
    assert await store.run_members(fake_redis, "rd-2") == []


async def test_a_dropped_door_leaves_every_index_and_one_that_is_not_kept_is_none(fake_redis) -> None:
    store = InteractionStore("w:")
    await store.add_waiter_door(fake_redis, _KEY, _door(), 100)

    await store.drop_waiter_door(fake_redis, _KEY)
    await store.drop_waiter_door(fake_redis, _KEY)
    await store.extend_waiter_door(fake_redis, _KEY, 100)

    assert await store.read_waiter_door(fake_redis, _KEY) is None
    assert await store.run_members(fake_redis, "rd-1") == []
    assert await fake_redis.smembers(store.subject_parks_key("agent", "a", "person", "pA")) == set()


async def test_a_merge_moves_the_door_of_a_waiting_run_to_the_new_subject(fake_redis) -> None:
    store = InteractionStore("w:")
    await store.add_waiter_door(fake_redis, _KEY, _door(), 100)

    assert await store.rekey_subject(fake_redis, kind="person", old_key="pA", new_key="pB") == [_KEY]

    assert await store.read_waiter_door(fake_redis, _KEY) == _door(person="pB")
    assert [await fake_redis.ttl(key) for key in _keys(store, "pB")] == [100] * 4


@pytest.mark.usefixtures("access_control_off")
@pytest.mark.parametrize("held", [True, False], ids=["held", "none-held"])
async def test_a_waiting_run_goes_on_as_its_door_has_it(monkeypatch, held: bool) -> None:
    door = _door() if held else None

    async def _read(chain_key: str) -> RunDoor | None:
        assert chain_key == _KEY
        return door

    monkeypatch.setattr(waiter_frame_module, "waiter_door", _read)

    async with waiter_frame(_KEY):
        seen = (current_caller_ask_landing(), drive_is_redelivered(), capture_fire_identity()[0])
        run = get_run_delivery_id()
        context = current_state_context()
        kept = (current_record_frames(), current_follow_up())

    assert kept == ((_door().record_frames, _door().follow_up) if held else ((), None))
    assert seen == (_LANDS if held else None, True, DEPLOYMENT_IDENTITY.user_id)
    assert run == "rd-1" if held else run
    assert (None if context is None else context.candidates) == (_about("pA") if held else None)


@pytest.mark.usefixtures("access_control_off")
async def test_a_waiting_run_with_no_door_has_neither_the_id_nor_the_address_of_the_run_that_woke_it() -> None:
    waker = RunDelivery("rd-waker", DeliveryAddress(tool="waker_tool", context=None))

    with run_delivery(waker):
        async with door_frame(None):
            first = (get_run_delivery_id(), get_run_delivery())
        async with door_frame(None):
            second = get_run_delivery_id()
        after = (get_run_delivery_id(), get_run_delivery())

    assert first[0] is not None
    assert first[1] is None
    assert len({first[0], second, "rd-waker"}) == 3
    assert after == ("rd-waker", waker.delivery)


_NAMES_NO_IDENTITY = pytest.mark.parametrize("door", [None, _door()], ids=["no-door", "door-without-identity"])


@_NAMES_NO_IDENTITY
async def test_a_waiting_run_that_names_no_identity_is_refused_with_access_control_on(
    monkeypatch, door: RunDoor | None
) -> None:
    set_access_control(monkeypatch, enable=True)

    with execution_identity_scope(_WAKER):
        with pytest.raises(RunIdentityUnboundError, match="it names no key"):
            async with door_frame(door):
                pytest.fail("the body was entered")
        after = (get_execution_identity(), caller_may_read_secrets())

    assert after == (_WAKER, True)


@pytest.mark.usefixtures("access_control_off")
@_NAMES_NO_IDENTITY
async def test_a_waiting_run_that_names_no_identity_goes_on_as_the_deployment_with_access_control_off(
    door: RunDoor | None,
) -> None:
    with execution_identity_scope(_WAKER):
        async with door_frame(door):
            inside = get_execution_identity()
        after = get_execution_identity()

    assert (inside, after) == (DEPLOYMENT_IDENTITY, _WAKER)


async def test_a_waiting_run_left_unbound_never_acts_as_the_run_that_woke_it() -> None:
    door = _door().model_copy(update={"identity": "own-key", "fingerprint": "fp"})

    with execution_identity_scope(_WAKER):
        wakers = acting_identity()
        async with door_frame(door, unbound=True):
            inside = (get_execution_identity(), caller_may_read_secrets(), acting_identity())
        after = (get_execution_identity(), caller_may_read_secrets(), acting_identity())

    assert inside == (None, False, None)
    assert after == (_WAKER, True, wakers)
    assert wakers is not None


async def test_a_waiting_run_whose_identity_is_refused_goes_on_only_to_be_ended(monkeypatch) -> None:
    door = _door().model_copy(update={"identity": "gone-key", "fingerprint": "fp"})

    async def _read(_chain_key: str) -> RunDoor:
        return door

    monkeypatch.setattr(waiter_frame_module, "waiter_door", _read)
    refused = IdentityBindError(door="continuation", cause="its key is gone")
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _refusing(refused))

    with pytest.raises(RunIdentityUnboundError, match="its key is gone"):
        async with waiter_frame(_KEY):
            pytest.fail("the body was entered")
    async with waiter_frame(_KEY, unbound=True):
        seen = (get_run_delivery_id(), current_caller_ask_landing(), drive_is_redelivered(), capture_fire_identity()[0])

    assert seen == ("rd-1", _LANDS, True, None)


def _refusing(refusal: IdentityBindError) -> Any:
    @contextlib.asynccontextmanager
    async def _bind(_identity: str, **_kwargs: Any) -> AsyncIterator[None]:
        raise refusal
        yield

    return _bind
