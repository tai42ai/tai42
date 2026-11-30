"""Ownership with access control off: the one principal is ``deployment``, which holds no key.

Over ``doors_stack`` (access control off), with no credential:

- on each core owned kind driven through its own routes, a create is owned by the ``deployment`` principal and private;
- a fire-later create naming ``runs_as`` is refused ``400 runs_as names a key the owner does not
  hold``, and one naming none is admitted with ``runs_as`` absent on the record — the record runs
  as the deployment;
- a note naming ``deployment`` lands on its feed and is read by it, and one naming any other id is
  refused ``400 audience <id> names no principal``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL

from tai42_e2e.stack import TaiStack

from ._ownership_support import (
    FIRE_LATER_KINDS,
    OWNED_KINDS,
    SCHEDULES,
    OwnedKindDoors,
    notifications_with_message,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:backend",
    "store:redis",
    "setting:ACCESS_CONTROL_ENABLE=false",
    "setting:conversations:redis",
    "setting:extension:schedule_task",
)

_RUNS_AS_NOT_HELD = "runs_as names a key the owner does not hold"

# The reserved job kwarg a schedule's ``runs_as`` key rides on.
_SCHEDULE_RUNS_AS_ARG = "backend_schedule_runs_as"


@pytest.mark.parametrize("kind", list(OWNED_KINDS.values()), ids=list(OWNED_KINDS))
async def test_a_create_is_owned_by_the_deployment(
    doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    api = doors_stack.api()
    name = slug(uniq, "deployment-owned")

    await kind.create(api, name, None, {}, 200)

    listed = await kind.listed(api)
    assert name in listed, listed
    row = listed[name]
    if row:
        assert row["owner"] == DEPLOYMENT_PRINCIPAL, row
        assert (row["visibility"], row["shared_with"]) == ("private", None), row


@pytest.mark.parametrize("kind", list(FIRE_LATER_KINDS.values()), ids=list(FIRE_LATER_KINDS))
async def test_a_fire_later_create_naming_runs_as_is_refused(
    doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    api = doors_stack.api()
    name = slug(uniq, "keyed")

    refusal = await kind.create(api, name, slug(uniq, "some-key"), {}, 400)

    assert refusal["error"] == _RUNS_AS_NOT_HELD, refusal
    assert name not in await kind.listed(api)


# The fire-later kinds whose list serves the record's ``runs_as``; the schedule's rides its job kwargs.
_LISTED_RUNS_AS_KINDS = {kind_id: kind for kind_id, kind in FIRE_LATER_KINDS.items() if kind is not SCHEDULES}


@pytest.mark.parametrize("kind", list(_LISTED_RUNS_AS_KINDS.values()), ids=list(_LISTED_RUNS_AS_KINDS))
async def test_a_fire_later_create_naming_no_runs_as_carries_none(
    doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    api = doors_stack.api()
    name = slug(uniq, "keyless")

    await kind.create(api, name, None, {}, 200)

    row = (await kind.listed(api))[name]
    assert row["owner"] == DEPLOYMENT_PRINCIPAL, row
    assert row["runs_as"] is None, row


async def test_a_schedule_created_naming_no_runs_as_carries_none(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    name = slug(uniq, "keyless-schedule")

    await SCHEDULES.create(api, name, None, {}, 200)

    async with doors_stack.mcp() as mcp:
        detail = (await mcp.call_tool("backend_get_schedule", {"name": name})).data
    assert detail["owner"] == DEPLOYMENT_PRINCIPAL, detail
    assert _SCHEDULE_RUNS_AS_ARG not in detail["kwargs"], detail


async def test_a_note_naming_the_deployment_lands_on_its_feed_and_another_id_is_refused(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    message = uniq("to-deployment")

    await api.post("/api/notifications", json={"message": message, "audience": DEPLOYMENT_PRINCIPAL})

    (record,) = await notifications_with_message(api, message)
    assert record["audience"] == DEPLOYMENT_PRINCIPAL, record
    other = uniq("other")
    refused = await api.request_raw("POST", "/api/notifications", json={"message": uniq("refused"), "audience": other})
    assert refused.status_code == 400, refused.text
    assert f"audience {other} names no principal" in refused.text
