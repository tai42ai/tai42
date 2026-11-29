"""The fire-later kinds each name the key they run as: the owner's, matched at every fire.

Over ``access_controlled_doors_stack`` (access control on), on the schedule, the hook, the trigger
link and the conversation route, each created by an editor account's key:

- a create naming no ``runs_as`` is refused ``400 a <kind> needs a key to run as: set runs_as``;
- a create naming another principal's key is refused ``400 runs_as names a key the owner does not
  hold``;
- the key's per-mint fingerprint, captured at the create, is matched at the fire: once the key is
  minted again under its id, a schedule's fire is refused onto its row's ``error`` and a hook's
  or a trigger link's fire answers ``503`` with the refusal — each the bind's one text.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import remint_key
from tai42_e2e.stack import TaiStack

from ._ownership_support import (
    FIRE_LATER_KINDS,
    HOOKS,
    SCHEDULES,
    TRIGGER_LINKS,
    OwnedKindDoors,
    as_key,
    seed_principal,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:backend",
    "setting:seeded-access-control",
    "store:redis",
    "setting:conversations:redis",
    "setting:extension:schedule_task",
)

_FIRE_LATER = pytest.mark.parametrize("kind", list(FIRE_LATER_KINDS.values()), ids=list(FIRE_LATER_KINDS))

_RUNS_AS_NOT_HELD = "runs_as names a key the owner does not hold"

# The bind's cause once the key the record names was minted again.
_REMINTED = "its key no longer matches the bound key identity"

# A whole-second cadence — a scheduler re-arms on integer seconds.
_INTERVAL_SECONDS = 2


def _bind_refusal(door: str) -> str:
    return f"the {door} door's identity cannot be bound: {_REMINTED}"


@_FIRE_LATER
async def test_a_create_naming_no_runs_as_is_refused(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq)
    name = slug(uniq, "keyless")

    refusal = await kind.create(as_key(stack, maker), name, None, {}, 400)

    assert refusal["error"] == f"a {kind.noun} needs a key to run as: set runs_as", refusal
    assert name not in await kind.listed(as_key(stack, maker))


@_FIRE_LATER
async def test_a_create_naming_another_principals_key_is_refused(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq), seed_principal(stack, uniq)
    name = slug(uniq, "borrowed")

    refusal = await kind.create(as_key(stack, maker), name, other.key_id, {}, 400)

    assert refusal["error"] == _RUNS_AS_NOT_HELD, refusal
    assert name not in await kind.listed(as_key(stack, maker))


def _fired(stack: TaiStack, key: str) -> list[str]:
    return [json.loads(raw)["value"] for raw in stack.records(key)]


@pytest.mark.needs("setting:backend-scheduler-process")
async def test_a_schedule_fire_under_a_reminted_key_fails_closed(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq)
    api = as_key(stack, maker)
    name = slug(uniq, "fingerprinted")
    await SCHEDULES.create(api, name, maker.key_id, {"cadence": {"kind": "interval", "every": _INTERVAL_SECONDS}}, 200)
    try:

        async def fired() -> list[str] | None:
            return _fired(stack, name) or None

        await wait_for_async(fired, deadline=30.0, message=f"schedule {name!r} never fired under its key")

        remint_key(stack.infra, stack.resources, maker)

        async def row_error() -> dict[str, Any] | None:
            row = (await SCHEDULES.listed(api))[name]
            error = row["error"]
            return error if error is not None and error["message"] == _bind_refusal("schedule") else None

        await wait_for_async(row_error, deadline=30.0, message=f"schedule {name!r} kept firing under a reminted key")
    finally:
        await api.delete(SCHEDULES.resource(name))


async def test_a_hook_fire_under_a_reminted_key_answers_503(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq)
    api = as_key(stack, maker)
    topic = slug(uniq, "fingerprinted-hook-topic")
    await HOOKS.create(api, topic, maker.key_id, {}, 200)
    public = ApiClient(stack.origin())

    fired = await public.request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text

    remint_key(stack.infra, stack.resources, maker)

    refused = await public.request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert refused.status_code == 503, refused.text
    assert refused.json() == {"status": "rejected", "topic": topic, "error": _bind_refusal("hook")}, refused.text


async def test_a_trigger_link_fire_under_a_reminted_key_answers_503(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq)
    api = as_key(stack, maker)
    topic = slug(uniq, "fingerprinted-topic")
    await HOOKS.create(api, topic, maker.key_id, {}, 200)
    link = await TRIGGER_LINKS.create(api, slug(uniq, "fingerprinted-link"), maker.key_id, {"topic": topic}, 200)
    public = ApiClient(stack.origin())

    fired = await public.request_raw("GET", f"/trigger/{link['token']}")
    assert fired.status_code == 200, fired.text

    remint_key(stack.infra, stack.resources, maker)

    refused = await public.request_raw("GET", f"/trigger/{link['token']}")
    assert refused.status_code == 503, refused.text
    assert refused.json() == {"status": "rejected", "error": _bind_refusal("trigger-link")}, refused.text
