"""``tai agents`` over the real versioned store: a template document validated, created and saved again from the version
read back, its versions tagged and listed, and the tables the lists print.

A document given to the CLI may carry the members a save resolves: the CLI leaves them out of what it sends.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.seeding import SeededKey, seed_editor_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_refusal, cli_text, run_tai, table_fields, table_rows
from tai42_e2e_kinds.names import FAKE_KIND, SIGNIN_CONNECTOR, SIGNIN_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "cli")


class _Tai:
    """``tai agents`` run as one editor-role principal's key."""

    def __init__(self, stack: TaiStack, key: SeededKey, cwd: Path) -> None:
        self.owner = key.owner_id
        self.api = key.api(stack.base_url())
        self._run = lambda *args, json_flag: run_tai(
            stack.origin(stack.port_a), key.token, cwd, "agents", *args, json_flag=json_flag
        )

    def json(self, *args: str) -> Any:
        return cli_json(self._run(*args, json_flag=True))

    def text(self, *args: str) -> str:
        return cli_text(self._run(*args, json_flag=False))

    def refusal(self, status: int, *args: str) -> str:
        return cli_refusal(self._run(*args, json_flag=False), status)


@pytest.fixture
def tai(agent_templates_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path) -> _Tai:
    stack = agent_templates_stack
    owner = uniq("tpl-owner").replace("_", "-")
    key = seed_editor_principal(stack.infra, stack.resources, owner_id=owner, key_id=f"{owner}-key")
    return _Tai(stack, key, tmp_path)


def _document(**over: Any) -> dict[str, Any]:
    return {"kind": FAKE_KIND, "instructions": "Answer in one line.", **over}


@pytest.mark.needs("kind:storage")
async def test_a_version_read_back_is_saved_again_as_the_next_one(
    tai: _Tai, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    folder, name = uniq("guides"), uniq("tpl")
    await tai.api.post("/api/storage/resources", json={"id": f"{folder}/a.md", "content_text": "# a guide"})
    folders = [{"name": "guide", "source": folder, "files": ["left-out.md"]}]
    file = tmp_path / "document.json"
    file.write_text(json.dumps(_document(name=name, skills=folders, kind_folders=folders)), encoding="utf-8")

    assert tai.json("validate", "--body-file", str(file)) == {"valid": True}
    created = tai.json("create", "--body-file", str(file))
    assert (created["name"], created["version"], created["owner"]) == (name, 1, tai.owner)
    pinned = [{"name": "guide", "source": folder, "files": [f"{folder}/a.md"]}]
    assert (created["skills"], created["kind_folders"]) == (pinned, pinned)

    first = tai.json("get-version", name, "1")
    assert (first["version"], first["is_current"], first["body"]["skills"]) == (1, True, pinned)
    saved = tai.json("save-version", name, "--body", json.dumps(first["body"]))
    assert (saved["version"], saved["skills"], saved["kind_folders"]) == (2, pinned, pinned)
    assert tai.json("get-version", name, "2")["body"] == first["body"]


async def test_the_tables_print_the_active_version_one_version_and_the_versions_with_their_tags(
    tai: _Tai, uniq: Callable[[str], str]
) -> None:
    name = uniq("tpl")
    tai.json("create", "--body", json.dumps(_document(name=name)))
    tai.json("save-version", name, "--body", json.dumps(_document(name=name, instructions="Answer in two lines.")))

    tagged = tai.json("set-version-tags", name, "1", "--tag", "stable", "--tag", "reviewed")
    assert tagged == {"name": name, "version": 1, "tags": ["stable", "reviewed"]}
    rows = table_rows(tai.text("versions", name))
    assert list(rows[0]) == ["version", "tags", "created_at", "is_current"]
    assert [(row["version"], row["tags"], row["is_current"]) for row in rows] == [
        ("1", '["stable", "reviewed"]', "false"),
        ("2", "[]", "true"),
    ]
    active = table_fields(tai.text("get", name))
    assert (active["name"], active["version"], active["instructions"]) == (name, "2", "Answer in two lines.")
    first = table_fields(tai.text("get-version", name, "1"))
    assert (first["version"], first["instructions"], first["is_current"]) == ("1", "Answer in one line.", "false")

    listed = table_rows(tai.text("list"))
    assert list(listed[0]) == ["name", "kind", "newest_version", "owner", "visibility", "enabled"]
    (row,) = [row for row in listed if row["name"] == name]
    assert list(row.values()) == [name, FAKE_KIND, "2", tai.owner, "private", "true"]

    assert tai.json("set-version-tags", name, "1") == {"name": name, "version": 1, "tags": []}


async def test_a_refused_document_prints_the_server_s_text_and_saves_nothing(
    tai: _Tai, uniq: Callable[[str], str]
) -> None:
    name = uniq("tpl")
    refused = json.dumps(_document(name=name, tools=["no_such_tool"]))
    assert tai.refusal(400, "validate", "--body", refused) == "unknown tool no_such_tool"
    assert tai.refusal(400, "create", "--body", refused) == "unknown tool no_such_tool"
    assert tai.refusal(404, "get", name) == f"agent {name} is not yours or does not exist"


async def test_the_kinds_table_names_each_kind_s_capabilities_and_sign_in(tai: _Tai) -> None:
    served = {row["name"]: row for row in (await tai.api.get("/api/agent-kinds"))["items"]}
    rows = {row["name"]: row for row in table_rows(tai.text("kinds"))}
    assert set(rows) == set(served)
    for kind, signin in ((FAKE_KIND, ""), (SIGNIN_KIND, SIGNIN_CONNECTOR)):
        row = rows[kind]
        assert list(row) == ["name", "description", "capabilities", "skills_path", "signin_connector"]
        assert json.loads(row["capabilities"]) == served[kind]["capabilities"]
        assert (row["description"], row["skills_path"], row["signin_connector"]) == (
            served[kind]["description"],
            served[kind]["skills_path"],
            signin,
        )
