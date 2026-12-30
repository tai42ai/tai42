"""The storage and templates grants' reach over the presence, list and entry doors, and a private file's reach.

A role granting one level of one tag reaches exactly its row, over a stored file its maker
shared with ``*``: presence answers every storage or templates grant; the storage list and entry
read answer ``storage`` at read or write; the templates list answers ``templates`` at read or
write; the templates entry door is a write-classed POST, so only ``templates: write`` opens it,
and a sharee reads a shared stored file there only while its role reads ``storage``. A private
stored file is out of every other principal's reach at both entry doors.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import quote

import pytest

from tai42_e2e.keys import signed_in_member
from tai42_e2e.stack import TaiStack

from ._rbac_support import create_role, create_user_with_role

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts:postgres",
    "kind:storage",
    "topology:replicas",
    "setting:seeded-access-control",
)


def _doors(resource_id: str) -> list[tuple[str, str, dict | None]]:
    return [
        ("GET", "/api/storage", None),
        ("GET", "/api/storage/resources", None),
        ("GET", f"/api/storage/entries/{quote(resource_id)}", None),
        ("GET", "/api/templates", None),
        ("POST", "/api/template", {"template_id": resource_id}),
    ]


# Per grant: the status each door of ``_doors`` answers, in order.
_REACH = {
    ("storage", "read"): [200, 200, 200, 403, 403],
    ("storage", "write"): [200, 200, 200, 403, 403],
    ("templates", "read"): [200, 403, 403, 200, 403],
    ("templates", "write"): [200, 403, 403, 200, 404],
}


@pytest.mark.parametrize(("tag", "level"), list(_REACH))
async def test_a_storage_or_templates_grant_reaches_its_doors(
    accounts_stack: TaiStack, uniq: Callable[[str], str], tag: str, level: str
) -> None:
    admin = accounts_stack.api(port=accounts_stack.port_a)
    _, maker = await signed_in_member(accounts_stack, admin, uniq)
    resource_id = f"{uniq('grants')}/note.txt"
    await maker.post("/api/storage/resources", json={"id": resource_id, "content_text": "Hello {{ name }}"})
    await maker.post(f"/api/storage/resources/{quote(resource_id)}/share", json={"with": "*"})
    try:
        role = uniq(f"{tag}-{level}")
        await create_role(admin, name=role, base_tier="editor", grants={tag: level})
        _, session_token = await create_user_with_role(accounts_stack, admin, uniq, role=role)
        holder = accounts_stack.api(port=accounts_stack.port_b).with_token(session_token)
        reached = []
        for method, path, body in _doors(resource_id):
            response = await holder.request_raw(method, path, json=body)
            reached.append(response.status_code)
        assert reached == _REACH[(tag, level)]
    finally:
        await maker.delete(f"/api/storage/resources/{resource_id}")


async def test_a_private_stored_file_is_out_of_another_principal_s_reach_at_both_entry_doors(
    accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    admin = accounts_stack.api(port=accounts_stack.port_a)
    resource_id = f"{uniq('private')}/note.txt"
    await admin.post("/api/storage/resources", json={"id": resource_id, "content_text": "private"})
    try:
        role = uniq("storage-templates-write")
        await create_role(admin, name=role, base_tier="editor", grants={"storage": "write", "templates": "write"})
        _, session_token = await create_user_with_role(accounts_stack, admin, uniq, role=role)
        holder = accounts_stack.api(port=accounts_stack.port_b).with_token(session_token)
        out_of_reach = {"error": f"file {resource_id} is not yours or does not exist"}
        assert await holder.get(f"/api/storage/entries/{quote(resource_id)}", expect=404) == out_of_reach
        assert await holder.post("/api/template", json={"template_id": resource_id}, expect=404) == out_of_reach
        assert resource_id not in await holder.get("/api/templates")
    finally:
        await admin.delete(f"/api/storage/resources/{resource_id}")
