"""A role's and a principal's policy name a stored file only once its maker shares it with ``*``.

Over ``access_controlled_doors_stack`` (access control on), the administrator acting through the
seeded root key: a principal's policy edit naming a maker's file that is private, then shared with
named principals, is refused ``400`` with the one text each time, and admitted once the maker
shares the file with ``*``, the file still the maker's. A role's rollback to a version naming the
maker's file, private and then shared with named principals, is refused the same way each time
and re-points nothing, and is admitted once the maker shares it with ``*`` again. A restore's role
and principal rows naming the maker's private file are each rejected with the text; a restore
carrying the ``*``-shared file's own row with them restores whole, the file before the rows that
name it.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import SeededKey
from tai42_e2e.stack import TaiStack

from ._ownership_support import FILES, as_key, seed_principal, slug

pytestmark = pytest.mark.needs("kind:identity", "kind:storage", "setting:seeded-access-control")

_SECTIONS = ["storage", "versioned_documents", "access_control"]


def _not_shared(kind: str, name: str, resource_id: str) -> str:
    return f"{kind} {name} names file {resource_id}, which is not shared with everyone"


async def _upload_condition(api: ApiClient, resource_id: str) -> None:
    await api.post("/api/storage/resources", json={"id": resource_id, "content_text": "true"})


def _condition_file(uniq: Callable[[str], str]) -> str:
    return f"{slug(uniq, 'everyone-shared')}/condition.jq"


async def test_a_principal_s_policy_naming_a_file_not_shared_with_everyone_is_refused_until_its_maker_shares_it(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    maker_api = as_key(stack, maker)
    resource_id = _condition_file(uniq)
    await _upload_condition(maker_api, resource_id)
    governed = seed_principal(stack, uniq)
    edit = f"/api/auth/api-keys/{governed.owner_id}"
    refusal = {"error": _not_shared("principal", governed.owner_id, resource_id)}

    assert await root.put(edit, json={"condition": {"id": resource_id}}, expect=400) == refusal
    await FILES.share(maker_api, resource_id, [governed.owner_id])
    assert await root.put(edit, json={"condition": {"id": resource_id}}, expect=400) == refusal

    await FILES.share(maker_api, resource_id, "*")
    edited = await root.put(edit, json={"condition": {"id": resource_id}})
    assert edited["updated"] is True, edited
    assert (await as_key(stack, governed).request_raw("GET", "/api/tools")).status_code == 200
    assert (await FILES.listed(maker_api))[resource_id]["owner"] == maker.owner_id
    await FILES.unshare(maker_api, resource_id)


def _role_condition(roles: list[dict[str, Any]], name: str) -> Any:
    return next(role for role in roles if role["name"] == name)["condition"]


def _restore_document(
    export: dict[str, Any], resource_id: str, role: str, maker: SeededKey, principal_id: str
) -> dict[str, Any]:
    """The export's rows the case restores: the file, the role with its active body naming it, a new principal."""
    sections = copy.deepcopy(export["sections"])
    documents = sections["versioned_documents"]
    (document,) = [row for row in documents["documents"] if (row["kind"], row["name"]) == ("role", role)]
    versions = [row for row in documents["versions"] if row["document_id"] == document["id"]]
    (active,) = [row for row in versions if row["version"] == document["active_version"]]
    active["body"]["condition"] = {"id": resource_id}
    (made,) = [row for row in sections["access_control"]["principals"] if row["user_id"] == maker.owner_id]
    principal = {**made, "user_id": principal_id, "policy": {**made["policy"], "condition": {"id": resource_id}}}
    return {
        **export,
        "sections": {
            "storage": {resource_id: sections["storage"][resource_id]},
            "versioned_documents": {"documents": [document], "versions": versions},
            "access_control": {"principals": [principal]},
        },
    }


async def _export(root: ApiClient) -> dict[str, Any]:
    return (await root.request_raw("POST", "/api/backup/export", json={"sections": _SECTIONS})).json()


async def _import(root: ApiClient, document: dict[str, Any]) -> dict[str, Any]:
    return await root.post(
        "/api/backup/import", json={"document": document, "sections": _SECTIONS, "mode": "overwrite"}
    )


@pytest.mark.needs("setting:router:backup")
async def test_a_restore_s_rows_naming_a_file_not_shared_with_everyone_are_rejected_and_restore_whole_once_shared(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    maker_api = as_key(stack, maker)
    resource_id = _condition_file(uniq)
    await _upload_condition(maker_api, resource_id)
    role = slug(uniq, "everyone-shared-role")
    await root.post("/api/auth/roles", json={"name": role, "base_tier": "viewer", "grants": {}})
    principal_id = slug(uniq, "restored-principal")
    live_condition = _role_condition(await root.get("/api/auth/roles"), role)

    refused = await _import(root, _restore_document(await _export(root), resource_id, role, maker, principal_id))

    assert refused["ok"] is False, refused
    (role_error,) = refused["sections"]["versioned_documents"]["errors"]
    assert role_error.endswith(_not_shared("role", role, resource_id)), refused
    (principal_error,) = refused["sections"]["access_control"]["errors"]
    assert principal_error.endswith(_not_shared("principal", principal_id, resource_id)), refused
    assert _role_condition(await root.get("/api/auth/roles"), role) == live_condition
    assert principal_id not in {row["user_id"] for row in await root.get("/api/auth/principals")}

    await FILES.share(maker_api, resource_id, "*")
    shared_export = await _export(root)
    await maker_api.delete(FILES.resource(resource_id))
    restored = await _import(root, _restore_document(shared_export, resource_id, role, maker, principal_id))

    assert restored["ok"] is True, restored
    assert restored["sections"]["storage"]["created"] == 1, restored
    assert _role_condition(await root.get("/api/auth/roles"), role) == {"id": resource_id}
    assert principal_id in {row["user_id"] for row in await root.get("/api/auth/principals")}
    row = (await FILES.listed(maker_api))[resource_id]
    assert (row["owner"], row["shared_with"]) == (maker.owner_id, "*"), row
    await FILES.unshare(maker_api, resource_id)


async def _active_version(root: ApiClient, role: str) -> int:
    listing = await root.get(f"/api/auth/roles/{role}/versions")
    (current,) = [row for row in listing["versions"] if row["is_current"]]
    return current["version"]


@pytest.mark.needs("setting:router:backup")
async def test_a_role_s_rollback_to_a_version_naming_a_file_not_shared_with_everyone_is_refused_until_shared(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    maker_api = as_key(stack, maker)
    resource_id = _condition_file(uniq)
    await _upload_condition(maker_api, resource_id)
    await FILES.share(maker_api, resource_id, "*")
    role = slug(uniq, "everyone-shared-rollback")
    await root.post("/api/auth/roles", json={"name": role, "base_tier": "viewer", "grants": {}})
    principal_id = slug(uniq, "rollback-principal")
    restored = await _import(root, _restore_document(await _export(root), resource_id, role, maker, principal_id))
    assert restored["ok"] is True, restored
    naming = await _active_version(root, role)
    await root.post(f"/api/auth/roles/{role}/grants", json={"upsert": {"tools": "read"}})
    rollback = f"/api/auth/roles/{role}/rollback"

    refusal = {"error": _not_shared("role", role, resource_id)}
    named = seed_principal(stack, uniq)

    await FILES.unshare(maker_api, resource_id)
    assert await root.post(rollback, json={"version": naming}, expect=400) == refusal
    await FILES.share(maker_api, resource_id, [named.owner_id])
    assert await root.post(rollback, json={"version": naming}, expect=400) == refusal
    assert _role_condition(await root.get("/api/auth/roles"), role) == {"id": resource_id}
    assert await _active_version(root, role) != naming

    await FILES.share(maker_api, resource_id, "*")
    rolled_back = await root.post(rollback, json={"version": naming})
    assert rolled_back["condition"] == {"id": resource_id}, rolled_back
    assert await _active_version(root, role) == naming
    assert (await FILES.listed(maker_api))[resource_id]["owner"] == maker.owner_id
    await FILES.unshare(maker_api, resource_id)
