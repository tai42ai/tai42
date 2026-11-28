"""A run parked under a door carrying a state binding, resumed with no receiver, lands its deferred updates.

Over ``doors_stack`` a hook whose state binding writes the run's ``answer`` onto a subject fires
``e2e_door_context_park``, which parks an async ask. A hook has no receiver: the park holds the
binding's updates until the run's real terminal. Answering the park resumes the run through its
stored continuation under ``continuation``, with no thread, since the hook's fire captured none;
the continuation's terminal applies the deferred update, so the subject's record holds the answer
and its write ledger names the ``continuation`` door.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.stack import TaiStack

from ._doors_support import slug, state_record_path, wait_probe_records

pytestmark = pytest.mark.needs(
    "kind:interactions",
    "kind:states",
    "probe-tools",
    "store:redis",
    "setting:tool:e2e_door_context_park",
)


async def test_a_receiverless_resume_lands_the_deferred_binding_updates(
    doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = doors_stack.api()
    state = uniq("door_deferred")
    key = uniq("park")
    topic = slug(uniq, "door-deferred-topic")
    subject = {"target_kind": "agent", "target_name": "relay", "kind": "thread", "key": key}
    await api.put(
        f"/api/states/{state}",
        json={
            "description": "e2e deferred binding target",
            "schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
            "subject_kinds": ["thread"],
            "default_subject_kind": "thread",
        },
    )
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "tool": "e2e_door_context_park",
            "tool_kwargs": {"record_key": key},
            "execution_key": uniq("door-deferred-exec"),
            "state_binding": {
                "states": [
                    {
                        "state": state,
                        "subject_expr": {
                            "content": '{target_kind: "agent", target_name: "relay", kind: "thread", key: .record_key}'
                        },
                        "updates": [{"jq": {"content": '[{op: "set", path: ["answer"], value: .answer}]'}}],
                    }
                ]
            },
        },
    )
    fired = await api.request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text

    (park,) = await wait_probe_records(doors_stack, f"door_context_park:{key}")
    assert (park["door"], park["thread"]) == ("hook", None), park
    # Parked: the binding's update waits for the run's terminal.
    assert await api.get(state_record_path(state, subject)) is None

    answer = uniq("door-deferred-answer")
    answered = await api.post(f"/api/interactions/{park['interaction_id']}/answer", json={"answer": answer})
    assert answered["status"] == "answered", answered

    (resumed,) = await wait_probe_records(doors_stack, f"door_context_resume:{park['interaction_id']}")
    assert (resumed["door"], resumed["thread"]) == ("continuation", None), resumed

    async def landed() -> dict[str, Any] | None:
        return await api.get(state_record_path(state, subject))

    record = await wait_for_async(landed, deadline=30.0, message=f"the deferred update never wrote {state!r}")
    assert record["data"] == {"answer": answer}, record
    writes = (await api.get(f"{state_record_path(state, subject)}/writes"))["items"]
    assert [write["origin"]["door"] for write in writes] == ["continuation"], writes
