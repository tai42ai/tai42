"""An extension is handed its tool's hints as types, so a branch built in another namespace is served as its tool is."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastmcp import Client

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.call_connection import connector_of

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__, "door_context", "as_the_platform")

_POSTPONED = "tests.tools._postponed_hint_fixtures"
_WITH_NONE = "tests.tools._none_hint_fixtures"
_RESTATED = "tests.tools._restated_return_fixtures"
_UNRESOLVED = "tests.tools._unresolved_hint_fixtures"
_OBJECTS = "tests.tools._object_tool_fixtures"
_ROW_PROPERTIES = {"count": {"type": "integer"}}


async def _by_run_tool(name: str, arguments: dict[str, Any]) -> Any:
    return await app.tools.run_tool(name, arguments)


async def _by_a_client(name: str, arguments: dict[str, Any]) -> Any:
    async with Client(app._fast_mcp) as client:
        return (await client.call_tool(name, arguments)).structured_content


def _served(
    module: str,
    tool: str,
    arguments: dict[str, Any],
    combo: tuple[str, ...] = ("sigwrap",),
    door: Callable[[str, dict[str, Any]], Awaitable[Any]] = _by_run_tool,
) -> tuple[Any, Any, Any]:
    """``tool`` and its branch under ``combo`` as served, and what the branch answers ``arguments`` at ``door``.

    With no ``combo`` the branch is the tool.
    """
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.app._fixtures.ext_kinds", "tests.tools._signature_extensions"],
            "tools": [
                {
                    "title": "hints",
                    "module": module,
                    "include": [tool],
                    "extensions": {tool: [list(combo)]} if combo else {},
                },
            ],
        }
    )

    async def run() -> tuple[Any, Any, Any]:
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            branch = "_".join((tool, *combo))
            return tools[tool], tools[branch], await door(branch, arguments)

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


def test_a_branch_answers_the_return_its_tools_signature_states() -> None:
    served, branch, answered = _served(_RESTATED, "row", {}, door=_by_a_client)

    assert branch.output_schema == served.output_schema
    assert branch.output_schema["properties"] == _ROW_PROPERTIES
    assert answered == {"count": 2}


def test_a_branch_answers_the_return_the_extension_under_it_states() -> None:
    _, branch, answered = _served(_RESTATED, "page", {}, ("counts", "sigwrap"), _by_a_client)

    assert branch.output_schema["properties"] == _ROW_PROPERTIES
    assert answered == {"count": 2}


def test_a_tool_that_takes_any_argument_answers_the_return_its_signature_states() -> None:
    served, _, answered = _served(_RESTATED, "open_row", {"more": 1}, (), _by_a_client)

    assert served.output_schema["properties"] == _ROW_PROPERTIES
    assert answered == {"count": 2}


@pytest.mark.parametrize("tool", ["injected", "injected_missing"])
def test_a_tool_with_a_hint_that_does_not_resolve_is_extended_as_it_is_served(tool: str) -> None:
    served, branch, answered = _served(_UNRESOLVED, tool, {"number": 3}, ("presents",), _by_a_client)

    assert branch.parameters == served.parameters
    assert answered == {"number": 6}


@pytest.mark.parametrize("extension", ["presents", "sigwrap"])
@pytest.mark.parametrize(
    ("tool", "arguments", "answer"),
    [
        ("called_object", {"number": 3}, {"number": 6}),
        ("annotated_object", {"number": 3, "limit": None}, {"number": 6, "limit": None}),
    ],
)
def test_an_object_is_extended_as_it_is_served(
    tool: str, arguments: dict[str, Any], answer: Any, extension: str
) -> None:
    served, branch, answered = _served(_OBJECTS, tool, arguments, (extension,), _by_a_client)

    assert branch.parameters == served.parameters
    assert answered == answer


def test_an_object_and_its_branch_use_the_connector_their_tools_row_names() -> None:
    served, branch, answered = _served(_OBJECTS, "inheriting_object", {"number": 3}, ("presents",))
    manifest = Manifest.model_validate(
        {"tools": [{"title": "objects", "module": _OBJECTS, "include": ["inheriting_object"], "connector": "acme"}]}
    )

    assert connector_of(manifest, served.fn) == "acme"
    assert connector_of(manifest, branch.fn) == "acme"
    assert answered == {"number": 9}


def test_an_extension_that_returns_an_objects_own_name_is_refused() -> None:
    with pytest.raises(Exception, match="Extension 'keeps_name' returned the same name 'called_object'"):
        _served(_OBJECTS, "called_object", {"number": 3}, ("keeps_name",))


@pytest.mark.parametrize("extension", ["writes_hint", "writes_signature", "returns_handed"])
@pytest.mark.parametrize(("module", "tool"), [(_POSTPONED, "number_of"), (_OBJECTS, "called_object")])
def test_a_wrapper_that_changes_the_arguments_through_what_it_is_handed_is_refused(
    module: str, tool: str, extension: str
) -> None:
    with pytest.raises(Exception, match=f"'{extension}' changed the schema of tool '{tool}'"):
        _served(module, tool, {}, (extension,))


def test_a_wrapper_that_changes_the_arguments_of_a_tool_with_a_hint_that_does_not_resolve_is_refused() -> None:
    with pytest.raises(Exception, match="name 'SupportsInt' is not defined"):
        _served(_UNRESOLVED, "injected", {"number": "3"}, ("writes_hint",))


@pytest.mark.parametrize("extension", ["presents", "sigwrap"])
def test_a_branch_of_an_object_is_described_as_its_tool_is(extension: str) -> None:
    served, branch, _ = _served(_OBJECTS, "undescribed_object", {"number": 3}, (extension,))

    assert served.description == "Return ``number`` as it is."
    assert branch.description == served.description


@pytest.mark.parametrize("extension", ["presents", "sigwrap"])
def test_a_branch_of_an_object_that_wraps_a_function_presents_that_function(extension: str) -> None:
    _, branch, answered = _served(_OBJECTS, "decorated", {"number": 3}, (extension,), _by_a_client)

    assert {name: "integer" in str(schema) for name, schema in branch.parameters["properties"].items()} == {
        "number": True,
        "limit": True,
    }
    assert answered == {"number": 3, "limit": None}


@pytest.mark.parametrize(
    ("tool", "arguments", "answer"),
    [
        ("open_object", {"number": 3, "more": 1}, {"number": 6, "more": 1}),
        ("partial_function", {"number": 3}, {"number": 9}),
    ],
)
def test_a_tool_that_is_no_function_answers(tool: str, arguments: dict[str, Any], answer: Any) -> None:
    _, _, answered = _served(_OBJECTS, tool, arguments, (), _by_a_client)

    assert answered == answer
