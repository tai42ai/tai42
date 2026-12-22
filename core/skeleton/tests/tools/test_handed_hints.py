"""An extension is handed its tool's hints as types, so a branch built in another namespace is served as its tool is."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__, "door_context", "as_the_platform")

_POSTPONED = "tests.tools._postponed_hint_fixtures"
_WITH_NONE = "tests.tools._none_hint_fixtures"


def _served(module: str, tool: str, arguments: dict[str, Any]) -> tuple[Any, Any, Any]:
    """``tool`` and its ``sigwrap`` branch as served, and what the branch answers ``arguments``."""
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.app._fixtures.ext_kinds"],
            "tools": [
                {"title": "hints", "module": module, "include": [tool], "extensions": {tool: [["sigwrap"]]}},
            ],
        }
    )

    async def run() -> tuple[Any, Any, Any]:
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            branch = f"{tool}_sigwrap"
            return tools[tool], tools[branch], await app.tools.run_tool(branch, arguments)

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("tool", "arguments", "answer"),
    [("sheet", {}, {"n": 1}), ("sheets", {}, [{"n": 1}]), ("number_of", {"sheet": {"n": 2}}, 2)],
)
def test_a_branch_presents_its_tools_schemas(tool: str, arguments: dict[str, Any], answer: Any) -> None:
    served, branch, answered = _served(_POSTPONED, tool, arguments)

    assert branch.parameters == served.parameters
    assert branch.output_schema == served.output_schema
    assert branch.output_schema is not None
    assert answered == answer


@pytest.mark.parametrize(
    ("module", "tool", "answer"), [(_POSTPONED, "result_object", {"n": 1}), (_WITH_NONE, "silent", None)]
)
def test_a_branch_advertises_no_output_schema_where_its_tool_advertises_none(
    module: str, tool: str, answer: Any
) -> None:
    served, branch, answered = _served(module, tool, {})

    assert served.output_schema is None
    assert branch.output_schema is None
    assert answered == answer
