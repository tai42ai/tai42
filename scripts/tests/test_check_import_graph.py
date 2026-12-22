"""The import-graph check of a shipped plugin package: its root rules and its walks over synthetic packages."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import check_import_graph as graph


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "root",
    ["__main__", "__mp_main__", "cython_runtime", "_virtualenv", "abc123__mypyc", "_cython_3_1", "_sysconfigdata_x"],
)
def test_an_interpreter_root_is_a_runtime_artifact(root: str) -> None:
    assert graph.is_runtime_artifact(root)


def test_a_dependency_root_is_no_runtime_artifact() -> None:
    assert not graph.is_runtime_artifact("pydantic")


def test_a_root_is_allowed_from_the_standard_library_the_allowlist_or_the_interpreter() -> None:
    allowed = frozenset({"pydantic"})
    assert graph.is_allowed_root("json", allowed)
    assert graph.is_allowed_root("pydantic", allowed)
    assert graph.is_allowed_root("_sysconfigdata_x", allowed)
    assert not graph.is_allowed_root("requests", allowed)


def test_the_source_root_of_a_dotted_package_is_its_nested_src_directory(tmp_path: Path) -> None:
    (tmp_path / "src" / "outer" / "inner").mkdir(parents=True)
    assert graph.package_source_root(tmp_path, "outer.inner") == tmp_path / "src" / "outer" / "inner"


def test_a_package_with_no_source_directory_is_refused_naming_the_path(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match=re.escape(str(tmp_path / "src" / "absent"))):
        graph.package_source_root(tmp_path, "absent")


def test_the_static_walk_collects_roots_at_every_nesting_depth_and_skips_relative_imports(tmp_path: Path) -> None:
    _write(tmp_path / "__init__.py", "import json\nfrom . import sibling\n")
    _write(
        tmp_path / "sub" / "deep.py",
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from typed_only.models import Model\n"
        "def call():\n    import in_function.part\n",
    )
    assert graph.static_import_roots(tmp_path) == {
        "json": {"__init__.py"},
        "typing": {"sub/deep.py"},
        "typed_only": {"sub/deep.py"},
        "in_function": {"sub/deep.py"},
    }


def test_the_static_offenders_are_the_roots_not_allowed_with_their_files_sorted(tmp_path: Path) -> None:
    _write(tmp_path / "b.py", "import stray\n")
    _write(tmp_path / "a.py", "import stray\nimport json\nimport listed\n")
    assert graph.static_import_offenders(tmp_path, frozenset({"listed"})) == {"stray": ["a.py", "b.py"]}


def test_a_source_root_with_no_source_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="no source files"):
        graph.static_import_roots(tmp_path)


@pytest.fixture
def importable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory on the runtime walk's import path."""
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    return tmp_path


def test_the_runtime_walk_names_a_root_only_a_submodule_imports(importable: Path) -> None:
    _write(importable / "bare_pkg" / "__init__.py", "")
    _write(importable / "walked_pkg" / "__init__.py", "")
    _write(importable / "walked_pkg" / "sub.py", "import json\nimport stray_dep\n")
    _write(importable / "stray_dep.py", "")
    ambient = frozenset(graph.runtime_import_offenders("bare_pkg", frozenset({"bare_pkg"})))
    assert graph.runtime_import_offenders("walked_pkg", ambient | {"walked_pkg"}) == ["stray_dep"]


def test_the_runtime_walk_binds_a_stub_app_the_package_registers_through(importable: Path) -> None:
    _write(
        importable / "registering_pkg" / "__init__.py",
        "from tai42_contract.app import tai42_app\n"
        "@tai42_app.tools.tool(name='probe')\ndef probe():\n    return 1\n"
        "assert probe() == 1\n",
    )
    graph.runtime_import_offenders("registering_pkg", frozenset())


def test_a_submodule_that_fails_to_import_fails_the_runtime_walk_with_its_error(importable: Path) -> None:
    _write(importable / "broken_pkg" / "__init__.py", "")
    _write(importable / "broken_pkg" / "sub.py", "raise RuntimeError('sub refused to load')\n")
    with pytest.raises(graph.ImportWalkError, match="sub refused to load"):
        graph.runtime_import_offenders("broken_pkg", frozenset())
