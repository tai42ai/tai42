"""A stored condition renders as the principal its run acts as: a key's policy condition as the key's
own principal, a hook's condition as the hook's key.

Over ``access_controlled_doors_stack`` (access control on), an editor account's key whose condition
names a stored file the account owns, or one its maker shared with ``*``, reaches every route its
scopes do; one whose condition names another maker's private file is refused at the guard,
``403``, whoever wrote the condition. A hook whose condition names its owner's private stored file
fires on a webhook delivery, where nothing but the hook's key is bound. A dispatched job's callback
whose condition names the submitter's private stored file renders it in the worker as the identity
the job carries, and runs its follow-up.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e import wait_for
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import signed_in_member
from tai42_e2e.seeding import ROOT_OWNER_ID, SeededKey
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import submit

from ._ownership_support import FILES, HOOKS, as_key, seed_principal, slug

pytestmark = pytest.mark.needs("kind:identity", "kind:storage", "setting:seeded-access-control")


async def _upload(api: ApiClient, resource_id: str) -> None:
    await api.post("/api/storage/resources", json={"id": resource_id, "content_text": "true"})


async def _condition(writer: ApiClient, key: SeededKey, resource_id: str) -> None:
    await writer.put(f"/api/auth/api-keys/{key.key_id}", json={"condition": {"id": resource_id}})


async def test_a_condition_naming_a_file_the_key_s_principal_owns_passes(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    key = seed_principal(stack, uniq)
    holder = as_key(stack, key)
    resource_id = f"{slug(uniq, 'cond')}/own.jq"
    await _upload(holder, resource_id)
    # An owned key changes no key's grants, and the administrator who writes the condition names
    # only a file it may use: the owner shares it with the writer, the file stays the owner's.
    await FILES.share(holder, resource_id, [ROOT_OWNER_ID])
    await _condition(stack.api(), key, resource_id)
    assert (await holder.request_raw("GET", "/api/tools")).status_code == 200


@pytest.mark.needs("kind:accounts")
async def test_a_condition_naming_a_file_shared_with_everyone_passes(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    _, maker = await signed_in_member(stack, root, uniq)
    resource_id = f"{slug(uniq, 'cond')}/shared.jq"
    await _upload(maker, resource_id)
    await FILES.share(maker, resource_id, "*")
    key = seed_principal(stack, uniq)
    try:
        holder = as_key(stack, key)
        await _condition(root, key, resource_id)
        assert (await holder.request_raw("GET", "/api/tools")).status_code == 200
    finally:
        await root.delete(f"/api/auth/api-keys/{key.key_id}")
        await maker.delete(f"/api/storage/resources/{resource_id}")


async def test_a_condition_naming_another_maker_s_private_file_is_refused_at_the_guard(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    resource_id = f"{slug(uniq, 'cond')}/private.jq"
    await _upload(root, resource_id)
    key = seed_principal(stack, uniq)
    try:
        await _condition(root, key, resource_id)
        response = await as_key(stack, key).request_raw("GET", "/api/tools")
        assert (response.status_code, response.json()) == (403, {"error": "Forbidden"})
    finally:
        await root.delete(f"/api/auth/api-keys/{key.key_id}")
        await root.delete(f"/api/storage/resources/{resource_id}")


async def test_a_hook_whose_condition_names_its_owner_s_private_file_fires_on_a_webhook(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq)
    api = as_key(stack, maker)
    topic = slug(uniq, "gated-hook-topic")
    gate = f"{topic}/gate.jq"
    await _upload(api, gate)
    await HOOKS.create(api, topic, maker.key_id, {"condition": {"id": gate}}, 200)
    try:
        delivered = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})
        assert delivered.status_code == 200, delivered.text
        wait_for(lambda: stack.records(topic) or None, deadline=30.0, message=f"hook {topic!r} never fired")
    finally:
        await api.delete(HOOKS.resource(topic))


@pytest.mark.needs("kind:backend", "probe-tools", "setting:extension:sync_task", "store:redis")
async def test_a_callback_whose_condition_names_the_submitter_s_private_file_runs_its_follow_up(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    maker = seed_principal(stack, uniq)
    api = as_key(stack, maker)
    record_key = slug(uniq, "callback-record")
    gate = f"{record_key}/gate.jq"
    await _upload(api, gate)
    callback = {
        "tool": "e2e_record",
        "condition": {"id": gate},
        "expr": {"content": f'{{key: "{record_key}", value: "fired"}}'},
    }
    # The synchronous run-tool route is fenced to administrators; the editor's key submits.
    await submit(api, "e2e_worker_info_sync_task", {"callback_kwargs": callback})
    wait_for(lambda: stack.records(record_key) or None, deadline=30.0, message="the callback never ran its follow-up")
