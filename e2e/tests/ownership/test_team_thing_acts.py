"""The administrator's transfer, disable and enable through the chokepoint's routes.

Over ``ownership_stack`` (access control on, the fixture plugin's owned kinds loaded):

- on every registered team-thing kind, the plugin's board among them, a disable writes ``enabled: false``, an enable
  ``enabled: true``, and a transfer with no ``to`` makes the record the caller's;
- a transfer to a person's principal named — a hand-provisioned ``human`` principal, a member's second principal —
  makes it theirs with ``runs_as`` kept;
- a route transferred away from its live owner refuses its next turn at the bind, its ``runs_as`` its former
  owner's key, until its new owner names a key of their own;
- a receiver that is a service principal is refused ``400``, one that has ended ``409``, nothing written;
- a retried default transfer answers ``404`` (the record is the caller's own then), and one to the receiver it
  already reached ``409 … is <to>'s already`` with ``transferred_at`` unmoved and no second notification;
- the caller's own disabled record answers a disable and a transfer ``404`` and is enabled by the caller;
- another maker's private record already enabled is answered unchanged by an enable;
- each act on a shared enabled record or on a personal kind's record answers ``404``;
- a member's every act is refused ``403``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest
from tai42_skeleton.authz.execution import RUNS_AS_NOT_HELD

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.principals import create_principal, disable_principal, display_name_of
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import TeamThingAct, act_on_team_thing, team_things_rows

from ._ownership_support import (
    FIRE_LATER_KINDS,
    NOTEBOOK_KIND_KEY,
    PRESETS,
    ROUTES,
    TEAM_THING_KEYS,
    OwnedKindDoors,
    as_key,
    create_owned,
    create_plugin_record,
    create_team_thing,
    notifications_with_message,
    seed_principal,
    sign_in_person,
    slug,
    transfer_told,
    two_principals_of_a_member,
)

pytestmark = pytest.mark.needs("kind:identity", "kind:accounts", "setting:seeded-access-control", "probe-tools")

_ACTS: list[TeamThingAct] = ["transfer", "disable", "enable"]


def _out_of_reach(noun: str, name: str) -> str:
    return f"{noun} {name} is not a team thing the administrator may act on or does not exist"


@pytest.mark.parametrize("kind_key", TEAM_THING_KEYS)
async def test_the_three_acts_reach_every_registered_team_thing_kind(
    ownership_stack: TaiStack, uniq: Callable[[str], str], kind_key: str
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    name = slug(uniq, "acted")
    await create_team_thing(stack, kind_key, maker, name)

    disabled = await act_on_team_thing(admin.key, kind_key, name, "disable")
    assert disabled == {"name": name, "kind": kind_key, "owner": maker.owner_id, "enabled": False}
    enabled = await act_on_team_thing(admin.key, kind_key, name, "enable")
    assert enabled == {"name": name, "kind": kind_key, "owner": maker.owner_id, "enabled": True}

    moved = await act_on_team_thing(admin.key, kind_key, name, "transfer")
    assert (moved["owner"], moved["transferred_by"], moved["enabled"]) == (admin.principal, admin.principal, True)
    assert await team_things_rows(admin.key, owners=[maker.owner_id], kind=kind_key) == []


@pytest.mark.parametrize("kind", list(FIRE_LATER_KINDS.values()), ids=list(FIRE_LATER_KINDS))
async def test_a_transfer_to_a_named_person_s_principal_keeps_runs_as(
    ownership_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    root = stack.api()
    receiver, _display = await create_principal(root, uniq, kind="human")
    receiver_key = root.with_token((await mint_key_for(root, uniq, receiver))[1])
    name = slug(uniq, "kept-key")
    await create_owned(stack, kind, maker, name)

    moved = await act_on_team_thing(admin.key, kind.kind_key, name, "transfer", to=receiver)

    assert (moved["owner"], moved["transferred_by"]) == (receiver, admin.principal)
    row = (await kind.listed(receiver_key))[name]
    assert (row["owner"], row["runs_as"]) == (receiver, maker.key_id), row
    assert name not in await kind.listed(as_key(stack, maker))


def _silent_probe_route(route: str) -> dict[str, Any]:
    """The fields that make a route's turn run its probe under the route's name and answer nothing."""
    return {"start_expr": {"content": f'{{record_key: "{route}"}}'}, "reply_expr": {"content": "null"}}


def _ran(record: dict[str, Any]) -> bool:
    return record["answer_status"] != "error" and record["error"] is None


async def _route_turn(stack: TaiStack, route: str, uniq: Callable[[str], str], owner: ApiClient) -> dict[str, Any]:
    """The record of one message the stack's root key sends ``route``, its turn waited for inline.

    ``owner`` is a client of the route's owner, whose read is the whole record.
    """
    sent = await stack.api().post(
        f"/api/conversations/{route}/messages",
        json={"external_user_id": uniq("route-user"), "text": uniq("route-text"), "wait_seconds": 20},
        expect=200,
    )
    return await owner.get(f"/api/conversations/{route}/messages/{sent['message_id']}")


@pytest.mark.needs("store:redis", "setting:conversations:redis")
async def test_a_route_transferred_away_from_its_live_owner_runs_no_turn_until_its_new_owner_re_keys_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    route = slug(uniq, "moved-route")
    await create_owned(stack, ROUTES, maker, route, extra=_silent_probe_route(route))
    assert _ran(await _route_turn(stack, route, uniq, as_key(stack, maker)))

    await act_on_team_thing(admin.key, ROUTES.kind_key, route, "transfer")

    refused = await _route_turn(stack, route, uniq, admin.key)
    assert refused["answer_status"] == "error", refused
    assert f"door's identity cannot be bound: {RUNS_AS_NOT_HELD}" in refused["error"], refused
    await ROUTES.create(admin.key, route, admin.key_id, _silent_probe_route(route), 200)
    assert _ran(await _route_turn(stack, route, uniq, admin.key))


async def test_a_member_s_second_principal_receives_a_transfer(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    root = stack.api()
    _first, second = two_principals_of_a_member()
    name = slug(uniq, "to-second")
    await create_owned(stack, PRESETS, maker, name)

    moved = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer", to=second)

    assert moved["owner"] == second
    second_key = root.with_token((await mint_key_for(root, uniq, second))[1])
    assert (await PRESETS.listed(second_key))[name]["owner"] == second


async def test_a_service_principal_and_an_ended_principal_are_refused_as_receivers(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    root = stack.api()
    service, _display = await create_principal(root, uniq, kind="service")
    ended, _display = await create_principal(root, uniq, kind="human")
    await disable_principal(root, ended)
    name = slug(uniq, "unmoved")
    await create_owned(stack, PRESETS, maker, name)

    refused = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer", to=service, expect=400)
    assert refused["error"] == f"principal {service} is not a person's", refused
    refused = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer", to=ended, expect=409)
    assert refused["error"] == (
        f"a record of kind preset cannot be owned by principal {ended}: the principal has ended"
    ), refused

    assert (await PRESETS.listed(as_key(stack, maker)))[name]["owner"] == maker.owner_id


async def test_a_retried_transfer_changes_nothing(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = await sign_in_person(stack, uniq, role="editor")
    receiver = await sign_in_person(stack, uniq, role="editor")
    named, defaulted = slug(uniq, "named"), slug(uniq, "defaulted")
    await PRESETS.create(maker.key, named, None, {}, 200)
    await PRESETS.create(maker.key, defaulted, None, {}, 200)

    moved = await act_on_team_thing(admin.key, PRESETS.kind_key, named, "transfer", to=receiver.principal)
    again = await act_on_team_thing(admin.key, PRESETS.kind_key, named, "transfer", to=receiver.principal, expect=409)
    assert again["error"] == f"preset {named} is {receiver.principal}'s already", again
    record = await receiver.key.get(PRESETS.resource(named))
    assert datetime.fromisoformat(record["transferred_at"]) == datetime.fromisoformat(moved["transferred_at"])
    root = stack.api()
    told = transfer_told(
        await display_name_of(root, admin.principal),
        "your",
        "preset",
        named,
        await display_name_of(root, receiver.principal),
        moved["transferred_at"],
    )
    assert len(await notifications_with_message(maker.account, told)) == 1

    await act_on_team_thing(admin.key, PRESETS.kind_key, defaulted, "transfer")
    retried = await act_on_team_thing(admin.key, PRESETS.kind_key, defaulted, "transfer", expect=404)
    assert retried["error"] == _out_of_reach("preset", defaulted), retried


async def test_the_caller_s_own_disabled_record_is_refused_a_disable_and_a_transfer_and_enabled_by_the_caller(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    name = slug(uniq, "own-disabled")
    await create_owned(stack, PRESETS, maker, name)
    await act_on_team_thing(admin.key, PRESETS.kind_key, name, "disable")
    await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer")

    rows = await team_things_rows(admin.key, owners=[admin.principal], kind=PRESETS.kind_key)
    assert {"name": name, "kind": PRESETS.kind_key, "owner": admin.principal, "enabled": False} in rows
    for act in ("disable", "transfer"):
        refused = await act_on_team_thing(admin.key, PRESETS.kind_key, name, act, expect=404)
        assert refused["error"] == _out_of_reach("preset", name), refused

    enabled = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "enable")
    assert enabled == {"name": name, "kind": PRESETS.kind_key, "owner": admin.principal, "enabled": True}
    retried = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "enable", expect=404)
    assert retried["error"] == _out_of_reach("preset", name), retried


async def test_an_enable_of_another_maker_s_enabled_private_record_answers_it_unchanged(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    name = slug(uniq, "already-enabled")
    await create_owned(stack, PRESETS, maker, name)

    enabled = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "enable")

    assert enabled == {"name": name, "kind": PRESETS.kind_key, "owner": maker.owner_id, "enabled": True}


@pytest.mark.parametrize("act", _ACTS)
async def test_each_act_on_a_shared_enabled_record_or_a_personal_kind_s_record_answers_404(
    ownership_stack: TaiStack, uniq: Callable[[str], str], act: TeamThingAct
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    shared, notebook = slug(uniq, "shared"), slug(uniq, "notebook")
    await create_owned(stack, PRESETS, maker, shared)
    await PRESETS.share(as_key(stack, maker), shared, "*")
    await create_plugin_record(stack, maker.token, "notebook", notebook)

    refused = await act_on_team_thing(admin.key, PRESETS.kind_key, shared, act, expect=404)
    assert refused["error"] == _out_of_reach("preset", shared), refused
    refused = await act_on_team_thing(admin.key, NOTEBOOK_KIND_KEY, notebook, act, expect=404)
    assert refused["error"] == _out_of_reach("notebook", notebook), refused
    refused = await act_on_team_thing(admin.key, "e2e-no-such-kind", shared, act, expect=400)
    assert refused["error"] == "kind e2e-no-such-kind is not a registered team-thing kind", refused


async def test_a_member_s_every_act_is_refused(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    stack = ownership_stack
    maker = seed_principal(stack, uniq)
    member = await sign_in_person(stack, uniq, role="editor")
    name = slug(uniq, "member-acted")
    await create_owned(stack, PRESETS, maker, name)

    for act in _ACTS:
        await act_on_team_thing(member.key, PRESETS.kind_key, name, act, expect=403)
    assert (await PRESETS.listed(as_key(stack, maker)))[name]["owner"] == maker.owner_id
