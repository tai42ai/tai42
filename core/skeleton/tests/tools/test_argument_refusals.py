"""A tool's arguments refused before its body runs: one value-free text, whichever door made the call."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastmcp import Client
from pydantic import BaseModel, ConfigDict

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server
from .conftest import client_tool_handle

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "preset_manager_restored", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


class Row(BaseModel):
    """One row of the tool's input."""

    model_config = ConfigDict(extra="forbid")

    count: int


class Named(BaseModel):
    """The other form of a note."""

    model_config = ConfigDict(extra="forbid")

    name: str


_INTEGER = "Input should be a valid integer, unable to parse string as an integer"
_RULES = f"limit: Missing required argument; rows.1.count: {_INTEGER}"
_REFUSED = {"rows": [{"count": 1}, {"count": "a-given-value"}]}


async def _in_process(name: str, arguments: dict[str, Any]) -> Any:
    return await app.tools.run_tool(name, arguments)


async def _by_handle(name: str, arguments: dict[str, Any]) -> Any:
    return await (await client_tool_handle(name)).invoke(arguments)


async def _over_mcp(name: str, arguments: dict[str, Any]) -> Any:
    async with Client(app.fastmcp) as client:
        return (await client.call_tool(name, arguments)).data


_DOORS = pytest.mark.parametrize("door", [_in_process, _by_handle, _over_mcp], ids=["in process", "handle", "mcp"])
_Door = Callable[[str, dict[str, Any]], Awaitable[Any]]


def _text(door: _Door, name: str, arguments: dict[str, Any], fixed: dict[str, Any] | None = None) -> tuple[str, int]:
    """The words ``door`` answers a failed call of ``name`` in, and how often ``tally``'s body ran."""
    ran: list[int] = []

    async def run() -> str:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def tally(limit: int, rows: list[Row] | None = None, note: Row | Named | None = None) -> int:
                """Count the rows."""
                ran.append(limit)
                return len(rows or [])

            @app.tools.tool(force=True)
            async def relays(question: str) -> int:
                """Call the other tool with arguments it refuses."""
                return await app.tools.run_tool("tally", _REFUSED)

            @app.tools.tool(force=True)
            async def reads(question: str) -> int:
                """Read a row of its own that holds no count."""
                return Row.model_validate({"count": question}).count

            await app.preset_manager.register("tally_set", "tally", fixed or {}, [], "Count the rows")
            with pytest.raises(Exception) as refused:  # noqa: PT011 - each door raises its own type, and the words alone are asked
                await door(name, arguments)
            return str(refused.value)

    return asyncio.run(run()), len(ran)


@_DOORS
def test_refused_arguments_are_named_by_field_and_rule_without_their_values(door: _Door) -> None:
    assert _text(door, "tally", _REFUSED) == (f"Error calling tool 'tally': invalid arguments: {_RULES}", 0)


@_DOORS
def test_a_presets_refused_arguments_read_the_same(door: _Door) -> None:
    arguments = {"limit": 1, **_REFUSED}
    words = f"Error calling tool 'tally_set': invalid arguments: rows.1.count: {_INTEGER}"
    assert _text(door, "tally_set", arguments) == (words, 0)


@_DOORS
@pytest.mark.parametrize("tool", ["tally", "tally_set"])
@pytest.mark.parametrize(
    ("arguments", "refusals"),
    [
        ({"limit": 1, "units": "a-given-value"}, "unknown field units"),
        ({"limit": 1, "rows": [{"count": 1, "units": "a-given-value"}]}, "unknown field rows.0.units"),
        ({"limit": 1, "note": {"name": "n", "units": 2}}, "unknown field note.units"),
        ({"units": 1}, "limit: Missing required argument; unknown field units"),
    ],
    ids=["an argument", "a nested key", "a key no form takes", "beside another refusal"],
)
def test_a_key_nothing_declares_is_named_with_its_place(
    door: _Door, tool: str, arguments: dict[str, Any], refusals: str
) -> None:
    text, ran = _text(door, tool, arguments)
    assert ran == 0
    assert text.startswith(f"Error calling tool {tool!r}: invalid arguments: ")
    assert set(text.split(": invalid arguments: ")[1].split("; ")) == set(refusals.split("; "))
    assert "a-given-value" not in text


@_DOORS
def test_a_refusal_met_in_a_tools_body_names_the_tool_whose_arguments_were_refused(door: _Door) -> None:
    text, _ = _text(door, "relays", {"question": "q"})
    framed = "" if door is _in_process else "Error calling tool 'relays': "
    assert text == f"{framed}Error calling tool 'tally': invalid arguments: {_RULES}"


@_DOORS
def test_a_body_s_own_validation_error_stays_its_own(door: _Door) -> None:
    text, _ = _text(door, "reads", {"question": "own-value"})
    assert "1 validation error for Row" in text
    assert "invalid arguments" not in text
