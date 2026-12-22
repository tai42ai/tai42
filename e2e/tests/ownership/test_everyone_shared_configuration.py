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

While a principal's policy names the maker's ``*``-shared file, the configuration holds it: the
maker's edit, unshare and share with named principals in ``*``'s place are each refused ``409``
naming the holder as the maker's role reads it, and admitted once the policy stops naming the
file. A restore's row of the named file with other content and ``*`` kept is written whole; a row
that would leave it private is rejected with the hold's text as the administrator reads it, the
file, its content and the policy as they were; a restore carrying a policy naming a ``*``-shared
file and that file's row private writes the policy and rejects the row; a restore whose policy row
is refused restores the lowering row of a file nothing live names and rejects the one of a file a
live policy names.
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


def _role_condition(roles: list[dict[str, Any]], name: str) -> Any:
    return next(role for role in roles if role["name"] == name)["condition"]


def _principal_row(export: dict[str, Any], maker: SeededKey, principal_id: str, resource_id: str) -> dict[str, Any]:
    """A new principal's row, the maker's own account row renamed, its policy naming ``resource_id``."""
    (made,) = [row for row in export["sections"]["access_control"]["principals"] if row["user_id"] == maker.owner_id]
    return {**made, "user_id": principal_id, "policy": {**made["policy"], "condition": {"id": resource_id}}}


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
    return {
        **export,
        "sections": {
            "storage": {resource_id: sections["storage"][resource_id]},
            "versioned_documents": {"documents": [document], "versions": versions},
            "access_control": {"principals": [_principal_row(export, maker, principal_id, resource_id)]},
        },
    }


async def _export(root: ApiClient) -> dict[str, Any]:
    return (await root.request_raw("POST", "/api/backup/export", json={"sections": _SECTIONS})).json()


async def _import(root: ApiClient, document: dict[str, Any]) -> dict[str, Any]:
    """Restore every section ``document`` carries, overwriting."""
    return await root.post(
        "/api/backup/import", json={"document": document, "sections": list(document["sections"]), "mode": "overwrite"}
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
    unnamed = await _active_version(root, role)
    unnamed_condition = _role_condition(await root.get("/api/auth/roles"), role)
    await root.post(f"/api/auth/roles/{role}/grants", json={"upsert": {"tools": "read"}})
    principal_id = slug(uniq, "rollback-principal")
    restored = await _import(root, _restore_document(await _export(root), resource_id, role, maker, principal_id))
    assert restored["ok"] is True, restored
    naming = await _active_version(root, role)
    rollback = f"/api/auth/roles/{role}/rollback"
    # Nothing live may name the file once it goes private: the role rolls back to a version that
    # does not name it, and the restored principal's policy stops naming it.
    await root.post(rollback, json={"version": unnamed})
    await _name_in_policy(root, principal_id, None)

    refusal = {"error": _not_shared("role", role, resource_id)}
    named = seed_principal(stack, uniq)

    await FILES.unshare(maker_api, resource_id)
    assert await root.post(rollback, json={"version": naming}, expect=400) == refusal
    await FILES.share(maker_api, resource_id, [named.owner_id])
    assert await root.post(rollback, json={"version": naming}, expect=400) == refusal
    assert _role_condition(await root.get("/api/auth/roles"), role) == unnamed_condition
    assert await _active_version(root, role) == unnamed

    await FILES.share(maker_api, resource_id, "*")
    rolled_back = await root.post(rollback, json={"version": naming})
    assert rolled_back["condition"] == {"id": resource_id}, rolled_back
    assert await _active_version(root, role) == naming
    assert (await FILES.listed(maker_api))[resource_id]["owner"] == maker.owner_id


def _holds(head: str, holder_lines: list[str], tail: str) -> str:
    lines = "".join(f"- {line}\n" for line in holder_lines)
    return f"{head} — held by:\n{lines}{tail}"


# The access-control kinds are an administrator's alone: an editor-role maker reads none of them.
_MAKER_HOLDER = "principal: 1 not readable with your role"
_MAKER_TAIL = "ask someone with access to 'access-control' to change those configurations first"
_ADMINISTRATOR_TAIL = "change those configurations first"


def _naming(principal_id: str, resource_id: str) -> str:
    return f"principal {principal_id!r} names {resource_id!r} at condition"


async def _name_in_policy(root: ApiClient, principal_id: str, resource_id: str | None) -> None:
    condition = None if resource_id is None else {"id": resource_id}
    edited = await root.put(f"/api/auth/api-keys/{principal_id}", json={"condition": condition})
    assert edited["updated"] is True, edited


async def _everyone_shared_file(maker_api: ApiClient, resource_id: str) -> None:
    await _upload_condition(maker_api, resource_id)
    await FILES.share(maker_api, resource_id, "*")


async def _content(api: ApiClient, resource_id: str) -> str:
    return (await api.get(f"/api/storage/entries/{resource_id}"))["content"]


async def _sharing(maker_api: ApiClient, resource_id: str) -> Any:
    return (await FILES.listed(maker_api))[resource_id]["shared_with"]


async def _policy_condition(root: ApiClient, principal_id: str) -> Any:
    principals = (await _export(root))["sections"]["access_control"]["principals"]
    (row,) = [row for row in principals if row["user_id"] == principal_id]
    return row["policy"].get("condition")


def _row_error(report: dict[str, Any], resource_id: str) -> str:
    """The one rejection a restore's report records for ``resource_id``'s storage row, in whichever section."""
    prefix = f"template {resource_id!r}: "
    (error,) = [
        error for section in report["sections"].values() for error in section["errors"] if error.startswith(prefix)
    ]
    return error.removeprefix(prefix)


def _storage_row(
    export: dict[str, Any], resource_id: str, shared_with: Any, content: str | None = None
) -> dict[str, Any]:
    row = copy.deepcopy(export["sections"]["storage"][resource_id])
    row["ownership"]["visibility"] = "private" if shared_with is None else "shared"
    row["ownership"]["shared_with"] = shared_with
    if content is not None:
        row["content_text"] = content
    return row


async def _restore(root: ApiClient, export: dict[str, Any], sections: dict[str, Any]) -> dict[str, Any]:
    """Restore ``sections`` in ``export``'s document."""
    return await _import(root, {**export, "sections": sections})


async def test_a_policy_naming_a_file_shared_with_everyone_holds_its_maker_s_edit_unshare_and_named_share(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    maker_api = as_key(stack, maker)
    resource_id = _condition_file(uniq)
    await _everyone_shared_file(maker_api, resource_id)
    governed = seed_principal(stack, uniq)
    await _name_in_policy(root, governed.owner_id, resource_id)
    named = seed_principal(stack, uniq)

    def held(act: str) -> str:
        return _holds(f"file {resource_id} cannot be {act}", [_MAKER_HOLDER], _MAKER_TAIL)

    unshared = await FILES.unshare(maker_api, resource_id, expect=409)
    assert unshared["error"] == held("unshared"), unshared
    narrowed = await FILES.share(maker_api, resource_id, [named.owner_id], expect=409)
    assert narrowed["error"] == held("shared with named principals"), narrowed
    edit = {"id": resource_id, "content_text": "false"}
    edited = await maker_api.post("/api/storage/resources", json=edit, expect=409)
    assert edited["error"] == held("edited"), edited
    assert await _content(maker_api, resource_id) == "true"
    assert await _sharing(maker_api, resource_id) == "*"

    await _name_in_policy(root, governed.owner_id, None)
    await maker_api.post("/api/storage/resources", json=edit)
    assert await _content(maker_api, resource_id) == "false"
    await FILES.share(maker_api, resource_id, [named.owner_id])
    assert await _sharing(maker_api, resource_id) == [named.owner_id]
    await FILES.unshare(maker_api, resource_id)
    assert await _sharing(maker_api, resource_id) is None


@pytest.mark.needs("setting:router:backup")
async def test_a_restore_s_row_of_a_held_file_is_written_whole_at_everyone_and_rejected_where_it_would_go_private(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    maker_api = as_key(stack, maker)
    resource_id = _condition_file(uniq)
    await _everyone_shared_file(maker_api, resource_id)
    governed = seed_principal(stack, uniq)
    await _name_in_policy(root, governed.owner_id, resource_id)
    export = await _export(root)

    lowered = await _restore(root, export, {"storage": {resource_id: _storage_row(export, resource_id, None, "false")}})

    assert lowered["ok"] is False, lowered
    held = _holds(
        f"file {resource_id} cannot be unshared", [_naming(governed.owner_id, resource_id)], _ADMINISTRATOR_TAIL
    )
    assert _row_error(lowered, resource_id) == held, lowered
    assert (await _sharing(maker_api, resource_id), await _content(maker_api, resource_id)) == ("*", "true")
    assert await _policy_condition(root, governed.owner_id) == {"id": resource_id}

    rewritten = await _restore(
        root, export, {"storage": {resource_id: _storage_row(export, resource_id, "*", "false")}}
    )

    assert rewritten["ok"] is True, rewritten
    assert rewritten["sections"]["storage"]["updated"] == 1, rewritten
    assert (await _sharing(maker_api, resource_id), await _content(maker_api, resource_id)) == ("*", "false")
    assert await _policy_condition(root, governed.owner_id) == {"id": resource_id}
    await _name_in_policy(root, governed.owner_id, None)
    await FILES.unshare(maker_api, resource_id)


@pytest.mark.needs("setting:router:backup")
async def test_a_restore_carrying_a_policy_naming_a_file_and_its_row_private_writes_the_policy_and_rejects_the_row(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    maker_api = as_key(stack, maker)
    resource_id = _condition_file(uniq)
    await _everyone_shared_file(maker_api, resource_id)
    principal_id = slug(uniq, "holding-principal")
    export = await _export(root)

    restored = await _restore(
        root,
        export,
        {
            "storage": {resource_id: _storage_row(export, resource_id, None, "false")},
            "access_control": {"principals": [_principal_row(export, maker, principal_id, resource_id)]},
        },
    )

    assert restored["ok"] is False, restored
    assert restored["sections"]["access_control"]["errors"] == [], restored
    assert await _policy_condition(root, principal_id) == {"id": resource_id}
    held = _holds(f"file {resource_id} cannot be unshared", [_naming(principal_id, resource_id)], _ADMINISTRATOR_TAIL)
    assert _row_error(restored, resource_id) == held, restored
    assert (await _sharing(maker_api, resource_id), await _content(maker_api, resource_id)) == ("*", "true")
    await _name_in_policy(root, principal_id, None)
    await FILES.unshare(maker_api, resource_id)


@pytest.mark.needs("setting:router:backup")
async def test_a_restore_whose_policy_row_is_refused_lowers_a_file_nothing_live_names_and_rejects_a_held_one(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    maker = seed_principal(stack, uniq)
    maker_api = as_key(stack, maker)
    directory = slug(uniq, "everyone-shared")
    free_id, held_id, private_id = (f"{directory}/{name}.jq" for name in ("free", "held", "private"))
    await _everyone_shared_file(maker_api, free_id)
    await _everyone_shared_file(maker_api, held_id)
    await _upload_condition(maker_api, private_id)
    governed = seed_principal(stack, uniq)
    await _name_in_policy(root, governed.owner_id, held_id)
    principal_id = slug(uniq, "refused-principal")
    export = await _export(root)

    restored = await _restore(
        root,
        export,
        {
            "storage": {
                free_id: _storage_row(export, free_id, None),
                held_id: _storage_row(export, held_id, None),
            },
            "access_control": {"principals": [_principal_row(export, maker, principal_id, private_id)]},
        },
    )

    assert restored["ok"] is False, restored
    (policy_error,) = restored["sections"]["access_control"]["errors"]
    assert policy_error.endswith(_not_shared("principal", principal_id, private_id)), restored
    assert principal_id not in {row["user_id"] for row in await root.get("/api/auth/principals")}
    assert await _sharing(maker_api, free_id) is None
    held = _holds(f"file {held_id} cannot be unshared", [_naming(governed.owner_id, held_id)], _ADMINISTRATOR_TAIL)
    assert _row_error(restored, held_id) == held, restored
    assert await _sharing(maker_api, held_id) == "*"
    assert await _policy_condition(root, governed.owner_id) == {"id": held_id}
    await _name_in_policy(root, governed.owner_id, None)
    await FILES.unshare(maker_api, held_id)
