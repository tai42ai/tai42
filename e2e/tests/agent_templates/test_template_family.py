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
from tai42_e2e.manifests import TEMPLATES_NETWORK_CEILING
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

    second = await api.post(f"/api/agents/{name}/versions", json=_template(instructions="Answer in two lines."))
    assert (second["version"], second["instructions"]) == (2, "Answer in two lines.")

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
    assert renamed_to not in {row["name"] for row in (await api.get("/api/agents"))["items"]}


async def test_validate_refuses_an_unknown_tool_and_a_network_above_the_ceiling(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = _person(agent_templates_stack, uniq)
    assert await api.post("/api/agents/validate", json=_template(tools=["generate_uuid", "docs_*"])) == {"valid": True}
    assert await api.post("/api/agents/validate", json=_template(tools=["no_such_tool"]), expect=400) == {
        "error": "unknown tool no_such_tool"
    }
    assert await api.post("/api/agents/validate", json=_template(network="egress"), expect=400) == {
        "error": f"network egress is above the deployment ceiling {TEMPLATES_NETWORK_CEILING}"
    }
    assert await api.post("/api/agents/validate", json=_template(network=TEMPLATES_NETWORK_CEILING)) == {"valid": True}
    assert await api.post("/api/agents/validate", json=_template(kind="absent-kind"), expect=400) == {
        "error": "kind absent-kind is not registered"
    }
    name = uniq("tpl")
    assert await api.post("/api/agents", json={**_template(tools=["no_such_tool"]), "name": name}, expect=400) == {
        "error": "unknown tool no_such_tool"
    }
    assert name not in {row["name"] for row in (await api.get("/api/agents"))["items"]}


async def test_a_template_saved_with_no_network_stores_none(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = _person(agent_templates_stack, uniq)
    name = uniq("tpl")
    await api.post("/api/agents", json={**_template(), "name": name})
    (version,) = await api.get(f"/api/agents/{name}/versions")
    assert version["body"]["network"] is None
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
    listing = await api.get("/api/agent-kinds")
    by_name = {row["name"]: row for row in listing["items"]}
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
    assert name not in {row["name"] for row in (await bob.get("/api/agents"))["items"]}
    assert await bob.get(f"/api/agents/{name}", expect=404) == {"error": f"agent {name} is not yours or does not exist"}

    shared = await alice.post(f"/api/agents/{name}/share", json={"with": [sharee]})
    assert (shared["visibility"], shared["shared_with"]) == ("shared", [sharee])
    rows = {row["name"]: row for row in (await bob.get("/api/agents"))["items"]}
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
    assert name not in {row["name"] for row in (await bob.get("/api/agents"))["items"]}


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
