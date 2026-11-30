"""A note a schedule's fire writes with no ``audience``, read through the feed per principal.

Over ``access_controlled_doors_stack`` (access control on, backend + scheduler): an editor account's
key schedules ``run_tool`` dispatching ``notify_user`` with no ``audience``, running as that key. Each
fire's note is addressed to the account's principal and carries the key, so the key — a restricted
key — reads its schedule's fires' records; another member's key and the administrator read none.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.stack import TaiStack

from ._ownership_support import SCHEDULES, as_key, notifications_with_message, seed_principal, slug

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:backend",
    "kind:interactions",
    "setting:seeded-access-control",
    "store:redis",
    "setting:backend-scheduler-process",
    "setting:extension:schedule_task",
)

# A whole-second cadence — a scheduler re-arms on integer seconds.
_INTERVAL_SECONDS = 2


async def test_a_schedule_fire_s_unaddressed_note_is_addressed_to_its_principal_and_read_by_its_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    member, other = seed_principal(stack, uniq), seed_principal(stack, uniq)
    key, outsider = as_key(stack, member), as_key(stack, other)
    name, message = slug(uniq, "noting"), uniq("fired-note")
    await key.post(
        "/api/schedules",
        json={
            "tool_name": "run_tool",
            "tool_kwargs": {"tool_name": "notify_user", "arguments": {"message": message}},
            "cadence": {"kind": "interval", "every": _INTERVAL_SECONDS},
            "schedule_name": name,
            "runs_as": member.key_id,
        },
    )
    try:

        async def noted() -> list[dict[str, Any]] | None:
            return await notifications_with_message(key, message) or None

        notes = await wait_for_async(noted, deadline=30.0, message=f"schedule {name!r} never wrote its note")
        assert {(note["audience"], note["owner"], note["key"]) for note in notes} == {
            (member.owner_id, member.owner_id, member.key_id)
        }
        for reader in (outsider, stack.api()):
            assert await notifications_with_message(reader, message) == []
    finally:
        await key.delete(SCHEDULES.resource(name))
