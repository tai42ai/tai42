"""Switching an agent kind on and off is the administrator's act.

A kind is on while the manifest's ``agents`` section names its item: the two agents-entries routes that write that
section are fenced, so an editor-role account's write is refused as every fenced route refuses, and an
administrator's is applied. A kind the administrator switches off leaves the kinds listing, on the API and the CLI,
and a template of it is refused at validate and at a session's open.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import agent_kind_row
from tai42_e2e.session_driving import person, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai
from tai42_e2e_kinds.names import FAKE_KIND, FAKE_KIND_MODULE

pytestmark = pytest.mark.needs("kind:identity", "kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: What a fenced route answers a principal that is not an administrator.
FENCE_REFUSAL = {"error": "Forbidden"}


async def _listed_kinds(api: ApiClient) -> set[str]:
    return {row["name"] for row in (await api.get("/api/agent-kinds"))["items"]}


async def test_a_non_administrator_s_write_to_the_agents_entries_is_refused_by_the_fence(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    member = person(sessions_stack, uniq)
    added = {"entries": [agent_kind_row(FAKE_KIND_MODULE)], "replace": True}
    assert await member.post("/api/agents-config/entries", json=added, expect=403) == FENCE_REFUSAL
    assert await member.delete(f"/api/agents-config/entries/{FAKE_KIND_MODULE}", expect=403) == FENCE_REFUSAL
    assert FAKE_KIND in await _listed_kinds(member)


@pytest.mark.needs("mutable", "cli")
async def test_a_kind_the_administrator_switches_off_leaves_the_listing_and_its_template_is_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    admin = sessions_stack.api()
    key = person_key(sessions_stack, uniq)
    member = key.api(sessions_stack.base_url())
    agent = await template(member, uniq)
    installed = await _listed_kinds(member)
    assert FAKE_KIND in installed

    await admin.delete(f"/api/agents-config/entries/{FAKE_KIND_MODULE}")
    assert await _listed_kinds(member) == installed - {FAKE_KIND}
    printed = run_tai(sessions_stack.origin(), key.token, tmp_path, "agents", "kinds")
    assert printed.returncode == 0, printed.stderr
    assert {row["name"] for row in json.loads(printed.stdout)["items"]} == installed - {FAKE_KIND}

    refused = f"kind {FAKE_KIND} is not registered"
    draft = {"kind": FAKE_KIND, "instructions": "Answer in one line."}
    assert await member.post("/api/agents/validate", json=draft, expect=400) == {"error": refused, "field": "kind"}
    assert await refusal_of(member, "POST", "/api/sessions", json={"agent": agent}) == (400, refused)

    await admin.post("/api/agents-config/entries", json={"entries": [agent_kind_row(FAKE_KIND_MODULE)]})
    assert await _listed_kinds(member) == installed
