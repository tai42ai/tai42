"""Tests for scripts/range_sync.py: the plugin scaffolds a non-plugin member ships, their descriptors and pyprojects.

The shared sample-tree builders live in _range_sync_support."""

from __future__ import annotations

from pathlib import Path

import pytest
from _range_sync_support import (
    _CONTRACTLESS_SCAFFOLD_YML,
    _SCAFFOLD_PYPROJECT,
    _SCAFFOLD_YML,
    _UNSHIPPED_SCAFFOLD_PYPROJECT,
    _UNSHIPPED_YMLS,
    _build_scaffold_tree,
)

import range_sync

_SCAFFOLD_DIR = _SCAFFOLD_PYPROJECT.removesuffix("/pyproject.toml")


def test_discover_scaffold_files(tmp_path: Path):
    _build_scaffold_tree(tmp_path)
    members = range_sync.discover_members(tmp_path)

    descriptors = [p.relative_to(tmp_path).as_posix() for p in range_sync.scaffold_descriptor_files(members, tmp_path)]
    assert descriptors == [_SCAFFOLD_YML, _CONTRACTLESS_SCAFFOLD_YML]
    pyprojects = [p.relative_to(tmp_path).as_posix() for p in range_sync.scaffold_pyproject_files(members, tmp_path)]
    assert pyprojects == [_SCAFFOLD_PYPROJECT]


def test_apply_rewrites_scaffold_to_global_range(tmp_path: Path):
    _build_scaffold_tree(tmp_path)
    before = {rel: (tmp_path / rel).read_bytes() for rel in (*_UNSHIPPED_YMLS, _CONTRACTLESS_SCAFFOLD_YML)}
    report = range_sync.apply(tmp_path)

    assert "contract: '>=2.0,<3'" in (tmp_path / _SCAFFOLD_YML).read_text()
    assert any(
        y == _SCAFFOLD_YML and old == ">=1.1,<2" and new == ">=2.0,<3" for y, old, new in report.contract_changes
    )

    # a scaffold with no contract range, and every copy the member does not ship,
    # are byte-identical afterwards
    for rel, original in before.items():
        assert (tmp_path / rel).read_bytes() == original, rel

    assert range_sync.check(tmp_path).dirty is False


def test_check_detects_scaffold_drift(tmp_path: Path):
    _build_scaffold_tree(tmp_path)
    report = range_sync.check(tmp_path)
    drifted = {y for y, _, _ in report.contract_changes}
    assert _SCAFFOLD_YML in drifted
    assert drifted.isdisjoint(_UNSHIPPED_YMLS)


def test_check_detects_scaffold_pyproject_drift(tmp_path: Path):
    _build_scaffold_tree(tmp_path)
    report = range_sync.check(tmp_path)

    assert [(path, c.old_req, c.new_req) for path, c in report.spec_changes] == [
        (_SCAFFOLD_DIR, "tai42-contract>=1.1,<2", "tai42-contract>=2.0,<3")
    ]


def test_scaffold_pyproject_cross_major_drift_asks_for_no_pin(tmp_path: Path):
    # a scaffold takes no pin table, so its cross-major rewrite is drift alone, never a warning to annotate one
    _build_scaffold_tree(tmp_path)
    report = range_sync.check(tmp_path)

    assert report.dirty
    assert report.warnings == []


def test_apply_rewrites_scaffold_pyproject_to_global_range(tmp_path: Path):
    _build_scaffold_tree(tmp_path)
    unshipped = (tmp_path / _UNSHIPPED_SCAFFOLD_PYPROJECT).read_bytes()
    range_sync.apply(tmp_path)

    text = (tmp_path / _SCAFFOLD_PYPROJECT).read_text()
    assert '"tai42-contract>=2.0,<3"' in text
    assert '"httpx>=0.28"' in text
    assert (tmp_path / _UNSHIPPED_SCAFFOLD_PYPROJECT).read_bytes() == unshipped
    assert range_sync.check(tmp_path).dirty is False


def test_query_files_a_scaffold_pyproject_move_under_its_member(tmp_path: Path):
    _build_scaffold_tree(tmp_path)
    members = range_sync.discover_members(tmp_path)
    units = range_sync.release_units(tmp_path, members)

    moves = range_sync.changes_by_unit(range_sync.check(tmp_path), units)

    assert set(moves) == {"core/cli", "plugins/demo"}
    assert _SCAFFOLD_PYPROJECT in {move.file for move in moves["core/cli"]}


def test_scaffold_pyproject_pin_table_raises(tmp_path: Path):
    _build_scaffold_tree(tmp_path)
    scaffold_py = tmp_path / _SCAFFOLD_PYPROJECT
    scaffold_py.write_text(scaffold_py.read_text() + '\n[tool.range-sync]\npinned = ["tai42-contract"]\n')
    with pytest.raises(RuntimeError, match="pin tables belong on member pyprojects"):
        range_sync.check(tmp_path)
