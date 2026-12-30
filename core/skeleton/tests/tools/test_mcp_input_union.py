"""A remote tool whose input is one of several objects is served, callable with any one of them.

The bound tool lists the fields of every member, one required only where every member requires it;
the call is validated against the union itself, so what is sent is one member's arguments under the
server's own names. A union with a member that is no object is refused.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastmcp import Client
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.utils.data.json_schema_util import json_schema_to_pydantic_model

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.tools.adapters.input_root import InputRoot, input_root
from tai42_skeleton.tools.adapters.mcp_tool_to_func import mcp_tool_to_func
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.mcp_surface import clean_server
from .._fakes.remote_mcp_tool import WireClient, remote_tool, served, tool_result

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]

_TEXT = {"type": "string"}
_NUMBER = {"type": "integer"}
_LIMIT = {**_NUMBER, "description": "how many", "minimum": 1, "default": 5}


def _object(properties: dict[str, Any], *required: str, **more: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required), **more}


def _closed(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return _object(properties, *required, additionalProperties=False)


_BY_ID = _closed({"id": _TEXT, "limit": _NUMBER}, "id")
_BY_NAME = _closed({"full-name": _TEXT, "limit": _NUMBER}, "full-name")


async def _run(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    async with served(input_schema, client) as name:
        return await app.tools.run_tool(name, arguments)


async def _through_the_mcp_edge(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    async with served(input_schema, client) as name, Client(app._fast_mcp) as mcp_client:
        return await mcp_client.call_tool(name, arguments)


@pytest.mark.parametrize("door", [_run, _through_the_mcp_edge], ids=["run_tool", "mcp-edge"])
@pytest.mark.parametrize("keyword", ["oneOf", "anyOf"])
@pytest.mark.parametrize(
    ("arguments", "sent"),
    [
        ({"id": "7"}, {"id": "7"}),
        ({"full_name": "Ada", "limit": 2}, {"full-name": "Ada", "limit": 2}),
    ],
    ids=["the-first-member", "the-second-member-under-its-wire-name"],
)
def test_either_set_of_fields_reaches_the_server(
    door: Any, keyword: str, arguments: dict[str, Any], sent: dict[str, Any]
) -> None:
    client = WireClient(tool_result())
    asyncio.run(door({"type": "object", keyword: [_BY_ID, _BY_NAME]}, client, arguments))
    assert client.sent == [sent]


@pytest.mark.parametrize(
    ("arguments", "rule"),
    [({}, "Field required"), ({"id": "7", "full_name": "Ada"}, "Extra inputs are not permitted")],
    ids=["neither", "a-mix"],
)
def test_arguments_no_member_takes_are_refused_as_the_calls_own_before_sending(
    arguments: dict[str, Any], rule: str
) -> None:
    client = WireClient(tool_result())
    with pytest.raises(ToolArgumentsRefusedError) as refused:
        asyncio.run(_run({"oneOf": [_BY_ID, _BY_NAME]}, client, arguments))
    assert str(refused.value) == f"Error calling tool 'srv__probe': invalid arguments: {rule}"
    assert client.sent == []


def test_the_bound_tool_lists_the_fields_of_every_member() -> None:
    first = _closed({"kind": {"const": "id"}, "id": _TEXT, "limit": _LIMIT}, "kind")
    second = _closed({"kind": {"const": "name"}, "name": _TEXT, "limit": _LIMIT}, "kind")

    async def advertised() -> dict[str, Any]:
        async with served({"oneOf": [first, second]}, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    parameters = asyncio.run(advertised())
    assert set(parameters["properties"]) == {"kind", "id", "limit", "name"}
    assert parameters["required"] == ["kind"]
    assert parameters["properties"]["limit"] == _LIMIT
    assert [arm["const"] for arm in parameters["properties"]["kind"]["anyOf"]] == ["id", "name"]
    assert parameters["additionalProperties"] is False


def test_an_argument_of_one_member_keeps_its_description() -> None:
    said = {**_TEXT, "description": "whose it is"}

    async def advertised() -> dict[str, Any]:
        members = [_closed({"id": said}, "id"), _closed({"name": _TEXT}, "name")]
        async with served({"oneOf": members}, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    assert asyncio.run(advertised())["properties"]["id"] == said


def _root(*members: dict[str, Any]) -> InputRoot:
    return input_root(json_schema_to_pydantic_model({"oneOf": list(members)}, "InputModel"), "probe")


def test_a_field_is_required_only_where_every_member_requires_it() -> None:
    root = _root(_closed({"a": _TEXT, "b": _TEXT}, "a", "b"), _closed({"a": _TEXT, "b": _TEXT}, "a"))
    assert {name: field.is_required() for name, field in root.fields.items()} == {"a": True, "b": False}


def test_a_union_is_open_where_a_member_is_and_takes_every_open_members_values() -> None:
    closed = _closed({"a": _TEXT}, "a")
    assert _root(closed, closed).is_open is False
    numbers = _object({"b": _TEXT}, "b", additionalProperties=_NUMBER)
    assert (_root(closed, numbers).is_open, _root(closed, numbers).extra_type) == (True, int)
    texts = {"type": "object", "additionalProperties": _TEXT}
    assert _root(numbers, texts).extra_type == int | str


def test_two_arguments_that_would_share_one_name_are_refused() -> None:
    with pytest.raises(TaiValidationError, match=r"'probe'.*'a_b'"):
        _root(_closed({"a-b": _TEXT}), _closed({"a_b": _TEXT}))


def test_a_union_with_a_member_that_is_no_object_is_refused() -> None:
    config = TaiMCPConfig(title="srv", config=MCPConfig(type="http", url="http://x/mcp"))
    tool = remote_tool({"oneOf": [_BY_ID, _TEXT]})
    with pytest.raises(TaiValidationError, match="a tool's input must be an object"):
        mcp_tool_to_func(config, tool, name="probe", module="mod")
