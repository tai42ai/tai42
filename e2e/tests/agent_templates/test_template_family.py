"""The agent-template family over the real versioned store: create and versioning, validate, the defaults, the kinds,
the share and the one list.

Each principal is an editor-role account acting through a seeded key; a template is its
creator's, private until shared. The stack's network ceiling is ``internal`` and its default
tools ``["docs_*"]``. No case opens a session.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.manifests import TEMPLATES_NETWORK_CEILING
from tai42_e2e.sandbox_profiles import SANDBOX_PROFILES_PATH, create_sandbox_profile
from tai42_e2e.seeding import seed_editor_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND, SIGNIN_CONNECTOR, SIGNIN_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


def _person(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[str, ApiClient]:
    """A fresh editor-role principal and a client acting as its key."""
    owner = uniq("tpl-owner").replace("_", "-")
    key = seed_editor_principal(stack.infra, stack.resources, owner_id=owner, key_id=f"{owner}-key")
    return owner, key.api(stack.base_url())


def _template(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"kind": FAKE_KIND, "instructions": "Answer in one line."}
    body.update(over)
    return body


async def test_create_version_tag_rollback_rename_and_delete(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, api = _person(agent_templates_stack, uniq)
    name = uniq("tpl")
    created = await api.post("/api/agents", json={**_template(), "name": name})
    assert (created["name"], created["version"], created["kind"], created["owner"]) == (name, 1, FAKE_KIND, owner)
    assert (created["visibility"], created["enabled"]) == ("private", True)

    second = await api.post(
        f"/api/agents/{name}/versions", json=_template(instructions="Answer in two lines.", retention_seconds=60)
    )
    assert (second["version"], second["instructions"]) == (2, "Answer in two lines.")
    assert (created["retention_seconds"], second["retention_seconds"]) == (None, 60)

    tagged = await api.put(f"/api/agents/{name}/versions/1/tags", json={"tags": ["stable"]})
    assert tagged == {"name": name, "version": 1, "tags": ["stable"]}
    versions = await api.get(f"/api/agents/{name}/versions")
    assert [(v["version"], v["tags"], v["is_current"]) for v in versions] == [
        (1, ["stable"], False),
        (2, [], True),
    ]

    rolled = await api.post(f"/api/agents/{name}/rollback", json={"version": 1})
    assert (rolled["version"], rolled["instructions"]) == (1, "Answer in one line.")

    renamed_to = uniq("tpl-renamed")
    renamed = await api.post(f"/api/agents/{name}/rename", json={"new_name": renamed_to})
    assert (renamed["name"], renamed["version"]) == (renamed_to, 1)
    assert await api.get(f"/api/agents/{name}", expect=404) == {"error": f"agent {name} is not yours or does not exist"}

    assert await api.delete(f"/api/agents/{renamed_to}") == {"name": renamed_to}
    assert renamed_to not in await listed_rows(api, "/api/agents")


async def test_validate_refuses_an_unknown_tool_and_a_sandbox_profile_out_of_reach(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, api = _person(agent_templates_stack, uniq)
    root = agent_templates_stack.api()
    assert await api.post("/api/agents/validate", json=_template(tools=["e2e_echo", "docs_*"])) == {"valid": True}
    assert await api.post("/api/agents/validate", json=_template(tools=["no_such_tool"]), expect=400) == {
        "error": "unknown tool no_such_tool",
        "field": "tools",
    }
    assert await api.post("/api/agents/validate", json=_template(tools=["do*cs"]), expect=400) == {
        "error": "invalid tools entry 'do*cs': a tool name or a pattern ending in *",
        "field": "tools",
    }
    above = {"name": uniq("profile"), "idle_seconds": 1800, "network": "egress"}
    assert await root.post(SANDBOX_PROFILES_PATH, json=above, expect=400) == {
        "error": f"network egress is above the deployment ceiling {TEMPLATES_NETWORK_CEILING}",
        "field": "network",
    }
    unshared = await create_sandbox_profile(root, uniq, network=TEMPLATES_NETWORK_CEILING)
    assert await api.post("/api/agents/validate", json=_template(sandbox_profile=unshared), expect=400) == {
        "error": f"sandbox_profile {unshared} is not yours or does not exist",
        "field": "sandbox_profile",
    }
    shared = await create_sandbox_profile(root, uniq, shared_with=[owner], network=TEMPLATES_NETWORK_CEILING)
    assert await api.post("/api/agents/validate", json=_template(sandbox_profile=shared)) == {"valid": True}
    assert await api.post("/api/agents/validate", json=_template(kind="absent-kind"), expect=400) == {
        "error": "kind absent-kind is not registered",
        "field": "kind",
    }
    name = uniq("tpl")
    assert await api.post("/api/agents", json={**_template(tools=["no_such_tool"]), "name": name}, expect=400) == {
        "error": "unknown tool no_such_tool",
        "field": "tools",
    }
    assert name not in await listed_rows(api, "/api/agents")


@pytest.mark.needs("kind:storage")
async def test_a_save_pins_each_stored_folder_s_files_and_refuses_a_folder_it_cannot_resolve(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = _person(agent_templates_stack, uniq)
    folder = uniq("guides")
    for path in (f"{folder}/a.md", f"{folder}/sub/b.md"):
        await api.post("/api/storage/resources", json={"id": path, "content_text": "# a guide"})
    pinned = {"source": folder, "files": [f"{folder}/a.md", f"{folder}/sub/b.md"]}
    name = uniq("tpl")
    created = await api.post(
        "/api/agents",
        json={
            **_template(
                skills=[{"name": "guide", "source": folder}], kind_folders=[{"name": "guide", "source": folder}]
            ),
            "name": name,
        },
    )
    assert created["skills"] == [{"name": "guide", **pinned}]
    assert created["kind_folders"] == [{"name": "guide", **pinned}]

    for field, noun in (("skills", "skill"), ("kind_folders", "kind folder")):
        refusals = [
            ([{"name": "a/b", "source": folder}], f"invalid {noun} name 'a/b': must be one path segment"),
            ([{"name": "g", "source": folder}, {"name": "g", "source": folder}], f"{noun} g is named twice"),
            (
                [{"name": "g", "source": folder, "files": []}],
                f"{noun} g: files is the platform's; a save resolves them",
            ),
            ([{"name": "g", "source": uniq("empty")}], None),
        ]
        for folders, refusal in refusals:
            answer = await api.post("/api/agents/validate", json=_template(**{field: folders}), expect=400)
            expected = refusal or f"{noun} g: no stored file under {folders[0]['source']}"
            assert answer == {"error": expected, "field": field}


async def test_a_template_saved_with_no_sandbox_profile_stores_none(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = _person(agent_templates_stack, uniq)
    name = uniq("tpl")
    await api.post("/api/agents", json={**_template(), "name": name})
    (version,) = await api.get(f"/api/agents/{name}/versions")
    assert version["body"]["sandbox_profile"] is None
    assert version["body"]["tools"] is None


async def test_the_defaults_carry_the_default_tools_and_the_two_fixed_lines(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = _person(agent_templates_stack, uniq)
    defaults = await api.get("/api/agent-defaults")
    assert defaults["tools"] == ["docs_*"]
    first, second = defaults["instructions"].splitlines()[:2]
    assert first == (
        "Never write a secret into the workspace: what you were given to sign in with is in your environment and "
        "your home, and nowhere else."
    )
    assert second == (
        "When you need to know how this platform works — its tools, routes, settings or concepts — use its docs "
        "tools before guessing."
    )


async def test_a_template_named_defaults_is_read_as_its_own_body(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, api = _person(agent_templates_stack, uniq)
    created = await api.post("/api/agents", json={**_template(instructions="Mine."), "name": "defaults"})
    assert (created["name"], created["owner"]) == ("defaults", owner)
    read = await api.get("/api/agents/defaults")
    assert (read["name"], read["version"], read["instructions"], read["owner"]) == ("defaults", 1, "Mine.", owner)
    assert await api.delete("/api/agents/defaults") == {"name": "defaults"}


async def test_the_kinds_listing_reports_each_installed_kind(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = _person(agent_templates_stack, uniq)
    by_name = await listed_rows(api, "/api/agent-kinds")
    assert set(by_name) == {FAKE_KIND, SIGNIN_KIND}
    fake = by_name[FAKE_KIND]
    assert fake["description"] == "A scripted engine that answers each turn from its script."
    assert fake["skills_path"] == ".skills"
    assert fake["signin_connector"] is None
    assert fake["kind_settings_schema"]["properties"]["reply_prefix"]["type"] == "string"
    assert by_name[SIGNIN_KIND]["signin_connector"] == SIGNIN_CONNECTOR


async def test_the_share_publishes_a_template_into_the_sharee_s_one_list(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, alice = _person(agent_templates_stack, uniq)
    sharee, bob = _person(agent_templates_stack, uniq)
    name = uniq("tpl")
    await alice.post("/api/agents", json={**_template(), "name": name})
    assert name not in await listed_rows(bob, "/api/agents")
    assert await bob.get(f"/api/agents/{name}", expect=404) == {"error": f"agent {name} is not yours or does not exist"}

    shared = await alice.post(f"/api/agents/{name}/share", json={"with": [sharee]})
    assert (shared["visibility"], shared["shared_with"]) == ("shared", [sharee])
    rows = await listed_rows(bob, "/api/agents")
    assert rows[name] == {
        "name": name,
        "kind": FAKE_KIND,
        "version": 1,
        "owner": owner,
        "visibility": "shared",
        "shared_with": [sharee],
        "enabled": True,
    }
    assert await bob.delete(f"/api/agents/{name}", expect=404) == {
        "error": f"agent {name} is not yours or does not exist"
    }

    await alice.post(f"/api/agents/{name}/unshare")
    assert name not in await listed_rows(bob, "/api/agents")


async def test_the_one_list_is_the_template_store_s_alone(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = _person(agent_templates_stack, uniq)
    names = {uniq("tpl"), uniq("tpl")}
    for name in names:
        await api.post("/api/agents", json={**_template(), "name": name})
    listing = await api.get("/api/agents")
    assert {row["name"] for row in listing["items"]} == names
    assert listing["total"] == len(names)
    assert all(
        set(row) == {"name", "kind", "version", "owner", "visibility", "shared_with", "enabled"}
        for row in listing["items"]
    )
