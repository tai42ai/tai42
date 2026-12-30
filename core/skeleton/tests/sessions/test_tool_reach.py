"""A session's tool reach: the template's names and patterns, the default, ``all-readable``, the gate."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.sessions import AgentTemplate, AgentTemplateOwnership
from tai42_contract.tools import TOOL_META_HIDDEN
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.sessions import template_reach, tool_reach

_NAMES = ["files_read", "files_write", "notes", "secret_admin"]


def _template(tools: Any) -> AgentTemplate:
    return AgentTemplate(name="helper", version=1, kind="neutral", instructions="Answer.", tools=tools)


@pytest.fixture(autouse=True)
def _the_template_is_alice_s(monkeypatch: pytest.MonkeyPatch) -> None:
    async def owned(_name: str) -> AgentTemplateOwnership:
        return AgentTemplateOwnership(owner="alice")

    monkeypatch.setattr(template_reach, "stored_template_ownership", owned)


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
            return dict.fromkeys(_NAMES, SimpleNamespace(meta=None))

    async def gate(app: object, names: list[str], held: object) -> set[str]:
        seen["names"] = list(names)
        return {name for name in names if name != "secret_admin"}

    monkeypatch.setattr(tool_reach, "tai42_app", type("App", (), {"tools": _Tools()})())
    monkeypatch.setattr(tool_reach, "tools_in_reach", gate)
    reach = await tool_reach.compute_tool_reach(_template("all-readable"), DEPLOYMENT_IDENTITY)
    assert reach == ["files_read", "files_write", "notes"]
    assert seen["names"] == _NAMES


@pytest.mark.parametrize("tools", ["all-readable", ["notes", "session_answer"], ["*"]])
async def test_a_hidden_tool_is_in_no_session_s_reach(monkeypatch: pytest.MonkeyPatch, tools: Any) -> None:
    class _Tools:
        async def get_tools(self) -> dict[str, object]:
            return {
                "notes": SimpleNamespace(meta={"tai42/other": True}),
                "session_answer": SimpleNamespace(meta={TOOL_META_HIDDEN: True}),
            }

    async def gate(app: object, names: list[str], held: object) -> set[str]:
        return set(names)

    monkeypatch.setattr(tool_reach, "tai42_app", type("App", (), {"tools": _Tools()})())
    monkeypatch.setattr(tool_reach, "tools_in_reach", gate)
    assert await tool_reach.compute_tool_reach(_template(tools), DEPLOYMENT_IDENTITY) == ["notes"]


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
