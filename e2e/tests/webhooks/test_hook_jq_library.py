"""The jq library in a hook's jq, through the stack.

The module's ``replicas_stack`` carries the suite's jq library files (``SUITE_JQ_LIBRARY``),
installed once through ``PUT /api/jq-library/files``; each jq program of the stack may call
their defs by name.

- ``test_a_hook_condition_calls_a_library_def`` — a hook whose ``condition`` calls a library def
  fires on the event the def accepts and finishes without firing on the one it refuses.
- ``test_a_changed_library_file_is_seen_by_the_next_fire`` — a library file changed through
  replica A is the def the next fire on replica B runs: the library door's eviction reloads the
  library on every replica, and the door answers which files it wrote and how many it kept.
- ``test_a_library_file_including_a_stored_text_holds_it_as_it_was_at_the_upload`` — a library file
  that includes a stored text holds it as the upload rendered it on both replicas; the text changed
  through the storage door reaches the def at the file's next upload.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.jq_library import SUITE_JQ_LIBRARY, put_jq_library
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for_async

pytestmark = [
    pytest.mark.needs("probe-tools", "store:redis", "mutable"),
    pytest.mark.usefixtures("suite_jq_library"),
]


@pytest.fixture(scope="module")
def suite_jq_library(replicas_stack: TaiStack) -> None:
    asyncio.run(put_jq_library(replicas_stack.api(port=replicas_stack.port_a), SUITE_JQ_LIBRARY))


async def _register_hook(api: ApiClient, *, topic: str, **contract: Any) -> None:
    body = {"name": f"{topic}-hook", "topic": topic, "target_kind": "tool", "target_name": "e2e_record"}
    await api.post("/api/hooks", json={**body, **contract})


async def _fire(api: ApiClient, topic: str, payload: dict[str, Any]) -> None:
    await api.request_raw("POST", f"/universal_webhook/{topic}", json=payload)


async def _recorded(stack: TaiStack, key: str) -> dict[str, Any]:
    async def first() -> dict[str, Any] | None:
        records = stack.records(key)
        return json.loads(records[0]) if records else None

    return await wait_for_async(first, deadline=20.0, message=f"the hook fire never recorded under {key!r}")


async def _runs_finished(api: ApiClient, topic: str) -> None:
    async def finished() -> bool:
        page = await api.get("/api/hook-runs?limit=200")
        return not [run for run in page["items"] if run["topic"] == topic]

    await wait_for_async(finished, deadline=20.0, message=f"the hook run on {topic} was never finished")


async def test_a_hook_condition_calls_a_library_def(replicas_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = replicas_stack.api(port=replicas_stack.port_a)
    topic = uniq("lib-topic").replace("_", "-")
    await _register_hook(
        api,
        topic=topic,
        condition={"content": "e2e_raised"},
        start_expr={"content": "{key: .marker, value: (.level | tostring)}"},
    )

    refused = uniq("refused")
    await _fire(api, topic, {"marker": refused, "level": 1})
    await _runs_finished(api, topic)
    assert replicas_stack.records(refused) == []

    accepted = uniq("accepted")
    await _fire(api, topic, {"marker": accepted, "level": 5})
    assert (await _recorded(replicas_stack, accepted))["value"] == "5"


async def test_a_changed_library_file_is_seen_by_the_next_fire(
    replicas_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = replicas_stack.api(port=replicas_stack.port_a)
    api_b = replicas_stack.api(port=replicas_stack.port_b)
    file = f"{uniq('labels')}.jq"
    label = uniq("label")
    first = await put_jq_library(api_a, {**SUITE_JQ_LIBRARY, file: f'def {label}: "first-" + .;'})
    assert (first["written"], first["deleted"], first["kept"]) == ([file], [], len(SUITE_JQ_LIBRARY))
    topic = uniq("lib-topic").replace("_", "-")
    await _register_hook(
        api_a,
        topic=topic,
        start_expr={"content": f"{{key: .marker, value: (.text | {label})}}"},
    )

    before = uniq("before")
    await _fire(api_b, topic, {"marker": before, "text": "body"})
    assert (await _recorded(replicas_stack, before))["value"] == "first-body"

    second = await put_jq_library(api_a, {**SUITE_JQ_LIBRARY, file: f'def {label}: "second-" + .;'})
    assert (second["written"], second["deleted"], second["kept"]) == ([file], [], len(SUITE_JQ_LIBRARY))
    after = uniq("after")
    await _fire(api_b, topic, {"marker": after, "text": "body"})
    assert (await _recorded(replicas_stack, after))["value"] == "second-body"


@pytest.mark.needs("kind:storage")
async def test_a_library_file_including_a_stored_text_holds_it_as_it_was_at_the_upload(
    replicas_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = replicas_stack.api(port=replicas_stack.port_a)
    api_b = replicas_stack.api(port=replicas_stack.port_b)
    text_id = f"parts/{uniq('mark')}.txt"
    await api_a.post("/api/storage/resources", json={"id": text_id, "content_text": "loud-"})
    label = uniq("mark")
    files = {**SUITE_JQ_LIBRARY, f"{uniq('marks')}.jq": f'def {label}: "{{% include "{text_id}" %}}" + .;'}
    await put_jq_library(api_a, files)
    topic = uniq("lib-topic").replace("_", "-")
    await _register_hook(
        api_a,
        topic=topic,
        start_expr={"content": f"{{key: .marker, value: (.text | {label})}}"},
    )

    before = uniq("before")
    await _fire(api_b, topic, {"marker": before, "text": "body"})
    assert (await _recorded(replicas_stack, before))["value"] == "loud-body"

    await api_a.post("/api/storage/resources", json={"id": text_id, "content_text": "quiet-"})
    after = uniq("after")
    await _fire(api_b, topic, {"marker": after, "text": "body"})
    assert (await _recorded(replicas_stack, after))["value"] == "loud-body"

    await put_jq_library(api_a, files)
    again = uniq("again")
    await _fire(api_b, topic, {"marker": again, "text": "body"})
    assert (await _recorded(replicas_stack, again))["value"] == "quiet-body"
