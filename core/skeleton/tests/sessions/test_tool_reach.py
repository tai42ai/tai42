"""A session's tool reach: the template's names and patterns, the default, ``all-readable``, the gate."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.sessions import tool_reach

_NAMES = ["files_read", "files_write", "notes", "secret_admin"]


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        (["notes"], ["notes"]),
        (["files_*"], ["files_read", "files_write"]),
        (["files_read", "note"], ["files_read"]),
        ("all-readable", _NAMES),
        ([], []),
    ],
)
def test_the_template_s_tools_select_names(tools: Any, expected: list[str]) -> None:
    assert tool_reach.selected_names(tools, _NAMES) == expected


def test_a_template_naming_no_tools_reads_the_deployment_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["notes"]')
    reset_all_settings()
    assert tool_reach.selected_names(None, _NAMES) == ["notes"]


async def test_the_reach_is_what_the_gate_s_listing_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class _Tools:
        async def get_tools(self) -> dict[str, object]:
            return dict.fromkeys(_NAMES, object())

    async def gate(app: object, names: list[str]) -> set[str]:
        seen["names"] = list(names)
        return {name for name in names if name != "secret_admin"}

    monkeypatch.setattr(tool_reach, "tai42_app", type("App", (), {"tools": _Tools()})())
    monkeypatch.setattr("tai42_skeleton.tools.dispatch_gate.tools_in_reach", gate)
    reach = await tool_reach.compute_tool_reach("all-readable", DEPLOYMENT_IDENTITY)
    assert reach == ["files_read", "files_write", "notes"]
    assert seen["names"] == _NAMES


@pytest.mark.parametrize(
    ("kept", "reach", "change"),
    [
        (None, ["a"], None),
        (["a"], ["a"], None),
        (["a"], ["a", "b"], {"added": ["b"], "removed": []}),
        (["a", "b"], ["b"], {"added": [], "removed": ["a"]}),
    ],
)
def test_the_difference_is_written_only_where_a_kept_reach_moved(
    kept: list[str] | None, reach: list[str], change: dict[str, list[str]] | None
) -> None:
    assert tool_reach.reach_change(kept, reach) == change
