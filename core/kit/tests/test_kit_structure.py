"""Structural gates: the leaf rule (kit imports only tai42_contract), and no test breaks the host-time rule."""

from __future__ import annotations

import ast
from pathlib import Path

import tai42_kit
from tai42_kit.host_time_check import host_time_breaks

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


def test_no_test_breaks_the_host_time_rule():
    """No test waits with no bound, bounds a wait or a duration on the host clock with a number written out, or waits in
    a form that returns silently at the one bound.

    A wait for something the test caused polls to ``WAIT_TIMEOUT_S`` (``poll_until``, ``poll_until_blocking``,
    ``wait_reached``); a stand-in's park is named (``park_until``, ``park_until_blocking``, ``park_until_first_done``);
    a verdict on a duration the product keeps runs on the virtual clock.
    """
    assert host_time_breaks(Path(__file__).parent) == []
