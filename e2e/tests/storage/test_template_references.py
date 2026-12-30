"""Stored-template ids at the definition doors and at the delete doors.

A definition naming a stored id the store lacks is refused with the site it names, and
stores nothing; once the id is uploaded the same definition is accepted. A stored object
a hook, a preset, a route, a schedule or a setting names, or one a named text includes,
cannot be deleted through either delete door, file or directory, until that holder lets go.
A file a deployment-wide setting or another principal's key names is its maker's, who shares
it with everyone signed in.

Over ``bridge_stack``: access control ON with the seeded root and the accounts provider, the
presets, hooks, schedules, conversations, api-keys, config, storage and templates doors, and
the probe tools, ``e2e_system_prompt_probe`` among them, whose input carries the
stored-template slot ``system_prompt``. The recurring schedule is stored on
``access_controlled_doors_stack``, whose tools carry a schedule branch.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key, signed_in_member
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:storage",
    "probe-tools",
    "setting:seeded-access-control",
    "setting:seeded-key-id=bridge-root",
)

# The seeded root key's id: the root holds it, so binds it as its hooks' and routes' identity.
_ROOT_KEY_ID = "bridge-root"
_SUMMARY_PROMPT_ENV = "SUMMARIZATION_MIDDLEWARE_SUMMARY_PROMPT"
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"
# The probe tool whose input carries the stored-template slot ``system_prompt``.
_PROMPT_PROBE = "e2e_system_prompt_probe"
# A cadence far enough out that the stored schedule never fires during its case.
_IDLE_INTERVAL_SECONDS = 3600


def _root_api(bridge_stack: tuple[TaiStack, str]) -> ApiClient:
    stack, root_token = bridge_stack
    return stack.api(stack.port_a).with_token(root_token)


def _missing(template_id: str, site: str) -> str:
    return f"stored id {template_id!r} at {site} is not a stored template"


async def _upload(api: ApiClient, template_id: str, content: str) -> None:
    await api.post("/api/storage/resources", json={"id": template_id, "content_text": content})


async def _refused(api: ApiClient, method: str, path: str, body: dict[str, Any]) -> str:
    response = await api.request_raw(method, path, json=body)
    assert response.status_code == 400, response.text
    return response.json()["error"]


async def _preset_names(api: ApiClient) -> list[str]:
    return [row["name"] for row in await api.get("/api/presets")]


def _hook(name: str, tool: str, uniq: Callable[[str], str], **fields: Any) -> dict[str, Any]:
    return {
        "name": name,
        "topic": uniq("events").replace("_", "-"),
        "target_kind": "tool",
        "target_name": tool,
        "runs_as": _ROOT_KEY_ID,
        **fields,
    }


def _route(**fields: Any) -> dict[str, Any]:
    return {
        "door": "api:conversations-messages",
        "target_kind": "tool",
        "target_name": "e2e_echo",
        "runs_as": _ROOT_KEY_ID,
        "callback_url": _UNREACHABLE_CALLBACK,
        **fields,
    }


async def _share_with_everyone(maker: ApiClient, template_id: str) -> None:
    await maker.post(f"/api/storage/resources/{quote(template_id)}/share", json={"with": "*"})


def _held_refusal(subject: str, *lines: str) -> str:
    held = "".join(f"- {line}\n" for line in lines)
    return f"{subject} cannot be deleted — held by:\n{held}remove those references first"


async def _assert_held(api: ApiClient, template_id: str, kind: str, line: str) -> None:
    """Both file deletes and both directory deletes answer 409 naming the one holder; the object stays."""
    directory = template_id.rsplit("/", 1)[0]
    file_refusal = _held_refusal(f"file {template_id}", line)
    dir_refusal = _held_refusal(f"directory {directory!r}", line)
    for method, path, body, refusal in (
        ("DELETE", f"/api/storage/resources/{template_id}", None, file_refusal),
        ("POST", "/api/delete-template", {"path": template_id}, file_refusal),
        ("DELETE", f"/api/storage/dirs/{directory}", None, dir_refusal),
        ("POST", "/api/delete-template-dir", {"path": directory}, dir_refusal),
    ):
        response = await api.request_raw(method, path, json=body)
        assert response.status_code == 409, f"{method} {path}: {response.status_code} {response.text}"
        answer = response.json()
        assert answer["error"] == refusal
        assert [(holder["kind"], holder["summary"]) for holder in answer["holders"]] == [(kind, line)]
    entry = await api.get(f"/api/storage/entries/{template_id}")
    assert entry["kind"] == "text"


async def test_a_preset_naming_a_missing_output_schema_is_refused_until_it_is_stored(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    schema_id = f"{uniq('schemas')}/out"
    name = uniq("schema-preset")
    body = {"name": name, "base_tool": "e2e_echo", "description": "echo", "output_schema": {"id": schema_id}}
    assert await _refused(api, "POST", "/api/presets", body) == _missing(schema_id, "output_schema")
    assert name not in await _preset_names(api)
    await _upload(api, schema_id, '{"type": "object"}')
    try:
        await api.post("/api/presets", json=body)
        assert name in await _preset_names(api)
        await api.delete(f"/api/presets/{name}")
    finally:
        await api.delete(f"/api/storage/resources/{schema_id}")


async def test_a_prompt_slot_id_is_read_at_the_preset_and_hook_doors(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    prompt_id = f"{uniq('prompts')}/missing"
    name = uniq("prompt-preset")
    prompt = {"system_prompt": {"id": prompt_id}}
    body = {"name": name, "base_tool": _PROMPT_PROBE, "description": "prompt slot", "fixed_kwargs": prompt}
    assert await _refused(api, "POST", "/api/presets", body) == _missing(prompt_id, "system_prompt")
    hook = _hook(uniq("prompt-hook"), _PROMPT_PROBE, uniq, tool_kwargs=prompt)
    assert await _refused(api, "POST", "/api/hooks", hook) == _missing(prompt_id, "tool_kwargs > system_prompt")
    # A locale variant alone does not satisfy the bare id.
    await _upload(api, f"{prompt_id}@he", "shalom")
    try:
        assert await _refused(api, "POST", "/api/presets", body) == _missing(prompt_id, "system_prompt")
        assert name not in await _preset_names(api)
        await _upload(api, prompt_id, "You answer briefly.")
        await api.post("/api/presets", json=body)
        assert name in await _preset_names(api)
        await api.delete(f"/api/presets/{name}")
    finally:
        await api.delete(f"/api/storage/resources/{prompt_id}@he")
        await api.delete(f"/api/storage/resources/{prompt_id}")


@pytest.mark.needs("kind:accounts", "kind:backend", "setting:conversations:redis")
async def test_every_other_definition_door_reads_its_stored_ids(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    _, maker = await signed_in_member(bridge_stack[0], api, uniq)
    jq_id = f"{uniq('jq')}/gate"
    hook = _hook(uniq("gate-hook"), "e2e_echo", uniq, condition={"id": jq_id})
    route_name = uniq("ref-route").replace("_", "-")
    route = _route(reply_expr={"id": jq_id})
    schedule = {
        "target_kind": "tool",
        "target_name": "e2e_echo",
        "tool_kwargs": {"payload": "once"},
        "start_expr": {"id": jq_id},
    }
    key_user = uniq("ref-key")
    key = {"user_id": key_user, "description": "condition key", "scopes": ["e2e-all"], "condition": {"id": jq_id}}

    refusals = [
        await _refused(api, "POST", "/api/hooks", hook),
        await _refused(api, "POST", f"/api/conversations/{route_name}", route),
        await _refused(api, "POST", "/api/schedules", schedule),
        await _refused(api, "POST", "/api/auth/api-keys", key),
    ]
    assert refusals == [
        f"invalid hook params: {_missing(jq_id, 'condition')}",
        f"invalid conversation route: {_missing(jq_id, 'reply_expr')}",
        f"invalid schedule: {_missing(jq_id, 'start_expr')}",
        _missing(jq_id, "condition"),
    ]

    await _upload(maker, jq_id, ".")
    # Another principal's configurations name the file: it is in every principal's reach.
    await _share_with_everyone(maker, jq_id)
    await api.post("/api/hooks", json=hook)
    await api.post(f"/api/conversations/{route_name}", json=route)
    await api.post("/api/schedules", json=schedule)
    await api.post("/api/auth/api-keys", json=key)

    await api.delete(f"/api/hooks/{hook['name']}")
    await api.delete(f"/api/conversations/{route_name}")
    await api.delete(f"/api/auth/api-keys/{key_user}")
    await maker.delete(f"/api/storage/resources/{jq_id}")


async def test_a_template_a_hook_names_is_held_until_the_hook_is_deleted(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    jq_id = f"{uniq('jq')}/gate"
    hook_name = uniq("holder-hook")
    await _upload(api, jq_id, ".ok")
    await api.post("/api/hooks", json=_hook(hook_name, "e2e_echo", uniq, condition={"id": jq_id}))
    try:
        await _assert_held(api, jq_id, "hook", f"hook {hook_name!r} names {jq_id!r} at condition")
    finally:
        await api.delete(f"/api/hooks/{hook_name}")
    await api.delete(f"/api/storage/resources/{jq_id}")


async def test_a_template_a_hook_s_condition_includes_is_held_until_the_hook_is_deleted(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    part_id, gate_id = f"{uniq('parts')}/part", f"{uniq('jq')}/gate"
    hook_name = uniq("including-hook")
    await _upload(api, part_id, ".ok")
    await _upload(api, gate_id, f'{{% include "{part_id}" %}}')
    await api.post("/api/hooks", json=_hook(hook_name, "e2e_echo", uniq, condition={"id": gate_id}))
    try:
        await _assert_held(api, part_id, "hook", f"hook {hook_name!r} names {gate_id!r} at condition")
    finally:
        await api.delete(f"/api/hooks/{hook_name}")
    await api.delete(f"/api/storage/resources/{part_id}")
    await api.delete(f"/api/storage/resources/{gate_id}")


@pytest.mark.needs("setting:conversations:redis")
async def test_a_template_a_route_names_is_held_until_the_route_is_deleted(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    jq_id = f"{uniq('jq')}/reply"
    route_name = uniq("holder-route").replace("_", "-")
    await _upload(api, jq_id, ".")
    await api.post(f"/api/conversations/{route_name}", json=_route(reply_expr={"id": jq_id}))
    try:
        line = f"conversation route {route_name!r} names {jq_id!r} at reply_expr"
        await _assert_held(api, jq_id, "conversation route", line)
    finally:
        await api.delete(f"/api/conversations/{route_name}")
    await api.delete(f"/api/storage/resources/{jq_id}")


@pytest.mark.needs("kind:backend", "setting:extension:schedule_task")
async def test_a_template_a_schedule_names_is_held_until_the_schedule_is_deleted(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = access_controlled_doors_stack.api()
    key_id, _ = await mint_admin_key(api, uniq)
    jq_id = f"{uniq('jq')}/start"
    schedule_name = uniq("holder-schedule").replace("_", "-")
    await _upload(api, jq_id, ".")
    schedule = {
        "target_kind": "tool",
        "target_name": "e2e_record",
        "tool_kwargs": {"key": schedule_name, "value": "fired"},
        "cadence": {"kind": "interval", "every": _IDLE_INTERVAL_SECONDS},
        "schedule_name": schedule_name,
        "runs_as": key_id,
        "start_expr": {"id": jq_id},
    }
    await api.post("/api/schedules", json=schedule)
    try:
        line = f"schedule {schedule_name!r} names {jq_id!r} at start_expr"
        await _assert_held(api, jq_id, "schedule", line)
    finally:
        await api.delete(f"/api/schedules/{schedule_name}")
    await api.delete(f"/api/storage/resources/{jq_id}")


async def test_a_template_a_preset_prompt_names_is_held_until_the_preset_is_deleted(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    prompt_id = f"{uniq('prompts')}/system"
    name = uniq("holder-preset")
    await _upload(api, prompt_id, "You answer briefly.")
    body = {
        "name": name,
        "base_tool": _PROMPT_PROBE,
        "description": "prompt slot",
        "fixed_kwargs": {"system_prompt": {"id": prompt_id}},
    }
    await api.post("/api/presets", json=body)
    try:
        await _assert_held(api, prompt_id, "preset", f"preset {name!r} names {prompt_id!r} at system_prompt")
    finally:
        await api.delete(f"/api/presets/{name}")
    await api.delete(f"/api/storage/resources/{prompt_id}")


@pytest.mark.needs("kind:accounts", "mutable")
async def test_a_template_the_summary_prompt_setting_names_is_held(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    api = _root_api(bridge_stack)
    # Its maker is an administrator: a refusal names a setting to a role that reads the configuration.
    _, maker = await signed_in_member(bridge_stack[0], api, uniq, role="admin")
    prompt_id = f"{uniq('prompts')}/summary"
    await _upload(maker, prompt_id, "Summarize the conversation.")
    # A deployment-wide setting may name only a stored file shared with everyone.
    await _share_with_everyone(maker, prompt_id)
    setting = json.dumps({"id": prompt_id})
    await api.post("/api/config/env", json={"env": {_SUMMARY_PROMPT_ENV: setting}})
    try:
        line = f"setting {_SUMMARY_PROMPT_ENV!r} names {prompt_id!r} at summary_prompt"
        response = await maker.request_raw("DELETE", f"/api/storage/resources/{prompt_id}")
        assert response.status_code == 409, response.text
        assert response.json()["error"] == _held_refusal(f"file {prompt_id}", line)
    finally:
        inline = json.dumps({"content": "Summarize the conversation."})
        await api.post("/api/config/env", json={"env": {_SUMMARY_PROMPT_ENV: inline}})
    await maker.delete(f"/api/storage/resources/{prompt_id}")
