"""The dead-code scan: what is reported unused, and what another library or a test uses."""

from __future__ import annotations

from pathlib import Path

import pytest
from _tree_support import write_tree

from _whole_repo_checks import dead_code
from _whole_repo_checks.dead_code import python_dead_code, typescript_dead_code
from _whole_repo_checks.node_tools import NodeToolError


def _python_keys(root: Path, files: dict[str, str]) -> list[str]:
    return sorted(found.key for found in python_dead_code(write_tree(root, files)))


def test_unused_python_code_is_found_with_its_place(tmp_path: Path) -> None:
    module = "class Unused: ...\n\n\ndef used(): ...\n\n\ndef unused(): ...\n\n\nused()\n"
    found = python_dead_code(write_tree(tmp_path, {"src/pack/a.py": module}))
    assert [(violation.key, violation.place) for violation in found] == [
        ("python src/pack/a.py: class Unused", "src/pack/a.py:1"),
        ("python src/pack/a.py: function unused", "src/pack/a.py:7"),
    ]


def test_a_use_in_a_test_counts_and_a_test_module_is_not_judged(tmp_path: Path) -> None:
    files = {
        "src/pack/a.py": "def helper(): ...\n",
        "tests/test_a.py": "from pack.a import helper\n\n\ndef stub(): ...\n\n\nhelper()\n",
    }
    assert _python_keys(tmp_path, files) == []


def test_what_a_framework_registers_or_names_and_what_a_cast_quotes_is_used(tmp_path: Path) -> None:
    module = (
        "from typing import cast\nfrom other import Quoted\n\n\n"
        "@tai42_app.tools.tool(name='x')\ndef tool(): ...\n\n\n"
        "@app.command\ndef command(): ...\n\n\ndef pytest_configure(): ...\n\n\n"
        "cast('list[Quoted]', tai42_app)\n"
    )
    assert _python_keys(tmp_path, {"src/pack/a.py": module}) == []


def test_members_are_judged_only_where_every_base_is_of_the_tree(tmp_path: Path) -> None:
    files = {
        "src/pack/base.py": (
            "import abc\nimport asyncio\n\n\nclass Base(abc.ABC): ...\n\n\nclass Wire(asyncio.Protocol): ...\n"
        ),
        "src/pack/same.py": "from typing import Protocol\n\n\nclass Thread(Protocol): ...\n",
        "src/pack/a.py": (
            "import threading as t\nfrom pack import base\nfrom pack.base import Base as Root\nfrom .base import Wire\n"
            "from threading import Thread\nfrom pack.same import Thread as Own\n\n\n"
            "class Inside(Root):\n    seen = 1\n    def judged(self): ...\n\n\n"
            "class Through(Wire):\n    def data_received(self): ...\n\n\n"
            "class Deeper(base.Wire):\n    field: int\n\n\n"
            "class Outside(t.Thread):\n    def run(self):\n        local = 1\n\n\n"
            "class Named(Thread):\n    def start(self): ...\n\n\n"
            "class OwnThread(Own):\n    def begin(self): ...\n\n\n"
            "print(Inside, Through, Deeper, Outside, Named, OwnThread)\n"
        ),
    }
    assert _python_keys(tmp_path, files) == [
        "python src/pack/a.py: method begin",
        "python src/pack/a.py: method judged",
        "python src/pack/a.py: variable local",
        "python src/pack/a.py: variable seen",
    ]


def test_a_python_file_that_does_not_parse_and_a_tree_without_one_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no Python file"):
        python_dead_code(write_tree(tmp_path, {"README.md": ""}))
    with pytest.raises(ValueError, match="could not read every file"):
        python_dead_code(write_tree(tmp_path, {"a.py": "def (:\n"}))


def test_a_tracked_file_missing_from_disk_is_refused_by_name(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {"a.py": "", "src/gone.py": ""})
    (root / "src/gone.py").unlink()
    with pytest.raises(FileNotFoundError, match=r"missing from disk: src/gone\.py"):
        python_dead_code(root)


def _configured(root: Path, monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    """Give the package ``pack`` of a made-up tree a configuration, beside the installed tools."""
    tools = root / "tools"
    (tools / "knip").mkdir(parents=True)
    text = f'{{"entry": ["{entry}"], "project": ["**/*.ts"], "ignoreExportsUsedInFile": true}}'
    (tools / "knip" / "area-pack.json").write_text(text, encoding="utf-8")
    monkeypatch.setattr(dead_code, "NODE_TOOLS", tools)


_PACKAGE = {
    "area/pack/package.json": "{}",
    "area/pack/index.ts": "import { used } from './a';\nconsole.log(used);\n",
    "area/pack/a.ts": (
        "export const used = 1;\nexport const unused = 2;\nexport type Shape = string;\n"
        "export const twice = () => 1;\nexport { twice as again };\n"
    ),
    "area/pack/alone.ts": "export const far = 1;\n",
}


def test_unused_typescript_code_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configured(tmp_path, monkeypatch, "index.ts")
    found = typescript_dead_code(write_tree(tmp_path / "tree", _PACKAGE))
    assert sorted((violation.key, violation.place) for violation in found) == [
        ("typescript area/pack/a.ts: export again", "area/pack/a.ts:5"),
        ("typescript area/pack/a.ts: export twice", "area/pack/a.ts:4"),
        ("typescript area/pack/a.ts: export unused", "area/pack/a.ts:2"),
        ("typescript area/pack/a.ts: type Shape", "area/pack/a.ts:3"),
        ("typescript area/pack/alone.ts: file alone.ts", "area/pack/alone.ts:1"),
    ]


def test_a_web_package_that_uses_all_it_holds_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configured(tmp_path, monkeypatch, "index.ts")
    files = {name: _PACKAGE[name] for name in ("area/pack/package.json", "area/pack/index.ts")}
    assert (
        typescript_dead_code(write_tree(tmp_path / "tree", files | {"area/pack/a.ts": "export const used = 1;\n"}))
        == []
    )


def test_a_configuration_that_matches_no_file_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configured(tmp_path, monkeypatch, "moved.ts")
    with pytest.raises(NodeToolError, match="exited 1"):
        typescript_dead_code(write_tree(tmp_path / "tree", _PACKAGE))


def test_a_package_without_a_configuration_and_a_tree_without_a_package_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configured(tmp_path, monkeypatch, "index.ts")
    root = write_tree(tmp_path / "tree", {"README.md": ""})
    with pytest.raises(ValueError, match=r"no package\.json"):
        typescript_dead_code(root)
    with pytest.raises(FileNotFoundError, match=r"area/other has a package\.json and no configuration"):
        typescript_dead_code(write_tree(root, {"area/other/package.json": "{}"}))
