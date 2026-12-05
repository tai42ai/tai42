"""A trigger-link fire is a kept hook run that carries the link's execution identity.

A fire runs the hook as the link's runs_as key and leaves no run behind. Once that key is
revoked, the next fire is still answered 200 (the event is kept), and its run is held as failed
with ``unauthorized`` before the hook acted, reported in a deployment-wide notice its hook's owner
also reads, until an operator discards it.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.hook_runs_index import failed_run, gone, listed
from tai42_e2e.notifications_feed import noted
from tai42_e2e.probe_records import record_values
from tai42_e2e.stack import TaiStack

from ._trigger_support import mint_link, no_auth, register_record_hook, wait_records

pytestmark = pytest.mark.needs("kind:identity", "setting:seeded-access-control", "probe-tools", "store:redis")


async def test_a_fire_after_its_runs_as_key_is_revoked_is_held_failed_as_unauthorized(
    trigger_stack: TaiStack, uniq: Callable[[str], str], exec_key: str
) -> None:
    stack = trigger_stack
    admin = stack.api(port=stack.port_a)
    topic = uniq("topic").replace("_", "-")
    rkey = uniq("rec")
    await register_record_hook(
        admin, topic, name=uniq("hook"), runs_as=exec_key, tool_kwargs={"key": rkey}, start_expr="{value: .x}"
    )
    link = await mint_link(admin, topic, ttl_seconds=None, runs_as=exec_key)
    public = no_auth(stack)

    first = await public.request_raw("POST", f"/trigger/{link['token']}", json={"x": "one"})
    assert (first.status_code, first.json()) == (200, {"status": "accepted"})
    assert wait_records(stack, rkey, count=1) == ["one"]

    await gone(admin, topic, deadline=10.0)

    await admin.delete(f"/api/auth/api-keys/{exec_key}")
    second = await public.request_raw("POST", f"/trigger/{link['token']}", json={"x": "two"})
    assert (second.status_code, second.json()) == (200, {"status": "accepted"})

    run = await failed_run(admin, topic, deadline=10.0)
    assert (run["last_error_kind"], run["acted"], run["attempts"]) == ("unauthorized", "", 1)
    assert record_values(stack, rkey) == ["one"]

    await noted(admin, run["id"])

    assert await admin.delete(f"/api/hook-runs/{run['id']}") == {"discarded": run["id"]}
    assert await listed(admin, topic) == []
