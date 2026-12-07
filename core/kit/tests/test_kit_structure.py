"""Structural gates: the leaf rule (kit imports only tai42_contract), and no test bounds time on the host clock."""

from __future__ import annotations

import ast
from pathlib import Path

import tai42_kit
from tai42_kit.time_testing import literal_host_time_bounds

_SRC = Path(tai42_kit.__path__[0])


def test_leaf_rule_imports_only_tai_contract():
    offenders: list[str] = []
    for path in _SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module]
                if isinstance(node, ast.ImportFrom) and node.module
                else []
            )
            for name in names:
                top = name.split(".")[0]
                if top.startswith("tai42_") and top not in ("tai42_kit", "tai42_contract"):
                    offenders.append(f"{path.name}: {name}")
    assert not offenders, offenders


def test_no_test_bounds_a_wait_or_a_duration_on_the_host_clock_with_a_number_written_out():
    assert literal_host_time_bounds(Path(__file__).parent) == []
