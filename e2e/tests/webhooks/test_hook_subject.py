"""The hook door of the platform state store — a webhook fire whose hook declares a
``subject`` writes the subject's record under the platform-stamped ``hook`` provenance,
and a keyed write under a TRACED attachment is stamped with ``_trace`` by the platform.

Over ``replicas_stack`` (the webhook home, backend ON, access control OFF): a hook binds
``state_apply`` with a ``subject`` whose ``key_expr`` reads the event payload.

- ``test_hook_subject_keys_record_and_ledgers_the_hook_door`` — a delivery carrying the
  key keys the subject, the tool's keyed op lands the record under the declared kind, and
  the write ledger records the ``hook`` door with the actor set to the acting principal — the
  ``deployment`` principal with access control off — and a null ``turn_id`` (a fire is not a
  conversation turn). A delivery whose payload lacks the key fails the fire loudly and writes no
  record.
- ``test_hook_keyed_write_under_a_traced_attachment_stamps_trace`` — the same fire, but the op
  writes under an attachment whose template traces, so each written item carries the platform's
  ``_trace`` stamp (meta / run / at), the same stamp any consumer's write gets (the platform
  stamps ``_trace`` under a traced attachment for EVERY door, not only one consumer's).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack
from tai42_e2e.state_records import declare_state, record_path, record_writes, wait_record

pytestmark = pytest.mark.needs("kind:states", "setting:tool:state_apply")

_TARGET_KIND = "agent"
_TARGET_NAME = "a-42"
_SUBJECT_KIND = "watch"
_SUBJECT_KEY = "w1"


async def _register_hook(api: ApiClient, *, topic: str, state: str, path: list[str]) -> None:
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "target_kind": "tool",
            "target_name": "state_apply",
            "tool_kwargs": {
                "state": state,
                "ops": [{"op": "set_by_key", "path": path, "key_field": "id", "value": {"id": _SUBJECT_KEY}}],
            },
            "subject": {
                "target_kind": _TARGET_KIND,
                "target_name": _TARGET_NAME,
                "kind": _SUBJECT_KIND,
                "key_expr": {"content": ".key"},
            },
        },
    )


def _subject(key: str) -> dict[str, str]:
    return {"target_kind": _TARGET_KIND, "target_name": _TARGET_NAME, "kind": _SUBJECT_KIND, "key": key}


async def _wait_record(api: ApiClient, state: str, key: str) -> dict[str, Any]:
    return await wait_record(
        api,
        record_path(state, _subject(key)),
        lambda written: written is not None,
        f"the hook fire never wrote the {key!r} record for {state!r}",
    )


async def test_hook_subject_keys_record_and_ledgers_the_hook_door(
    replicas_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = replicas_stack.api(port=replicas_stack.port_a)
    state = uniq("watchstatus")
    # The base schema carries the keyed array itself (no attachment) so the door + subject
    # provenance is exercised on a plain keyed write.
    await declare_state(api, state, _SUBJECT_KIND, {"items": {"type": "array"}})
    topic = uniq("watch-topic").replace("_", "-")
    await _register_hook(api, topic=topic, state=state, path=["items"])

    # A delivery WITHOUT the key: the subject cannot be keyed, so the fire fails loudly and
    # writes nothing — fired first so the later one-subject assertion also proves it.
    await api.request_raw("POST", f"/universal_webhook/{topic}", json={"nokey": "payload"})
    # A delivery carrying the key: the fire keys the subject and the tool writes the record.
    await api.request_raw("POST", f"/universal_webhook/{topic}", json={"key": _SUBJECT_KEY, "label": "status"})

    record = await _wait_record(api, state, _SUBJECT_KEY)
    assert record["data"]["items"][0]["id"] == _SUBJECT_KEY
    # The record is keyed under the declared kind and the exact key the subject resolved.
    assert record["subject"]["kind"] == _SUBJECT_KIND
    assert record["subject"]["key"] == _SUBJECT_KEY

    writes = await record_writes(api, record_path(state, _subject(_SUBJECT_KEY)))
    assert writes, "the hook fire wrote no ledger row"
    origin = writes[0]["origin"]
    assert origin["door"] == "hook"
    assert origin["actor"] == DEPLOYMENT_PRINCIPAL
    assert origin["turn_id"] is None, origin

    # The failed (keyless) fire created no record: the state holds exactly the one subject.
    subjects = await api.get(f"/api/states/{state}/subjects")
    assert [s["subject"]["key"] for s in subjects["subjects"]] == [_SUBJECT_KEY], subjects


async def test_hook_keyed_write_under_a_traced_mount_stamps_trace(
    replicas_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = replicas_stack.api(port=replicas_stack.port_a)
    state = uniq("tracedwatch")
    template = uniq("trace-tmpl").replace("_", "-")
    await declare_state(api, state, _SUBJECT_KIND, {"note": {"type": "string"}})
    # A traced template lands ``a.items`` (each item admits ``_trace``); a write under the
    # attachment is ``_trace``-stamped by the platform for EVERY door.
    await api.put(
        f"/api/state-templates/{template}",
        json={
            "document": {
                "kind": "state-template",
                "name": template,
                "schema": {
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {"type": "object", "properties": {"id": {"type": "string"}}},
                        }
                    },
                },
                "trace": {"enabled": True},
            }
        },
    )
    await api.put(
        f"/api/states/{state}/attachments/{template}",
        json={"path": ["a"], "parameters": {}, "declarations": {}},
    )

    topic = uniq("traced-topic").replace("_", "-")
    await _register_hook(api, topic=topic, state=state, path=["a", "items"])
    await api.request_raw("POST", f"/universal_webhook/{topic}", json={"key": _SUBJECT_KEY, "label": "status"})

    record = await _wait_record(api, state, _SUBJECT_KEY)
    item = record["data"]["a"]["items"][0]
    assert item["id"] == _SUBJECT_KEY
    # The platform stamped ``_trace`` under the traced attachment — meta / run / at present.
    trace = item["_trace"]
    assert {"meta", "run", "at"} <= set(trace), trace
    assert trace["at"], trace

    writes = await record_writes(api, record_path(state, _subject(_SUBJECT_KEY)))
    assert writes[0]["origin"]["door"] == "hook"
    assert writes[0]["origin"]["actor"] == DEPLOYMENT_PRINCIPAL
