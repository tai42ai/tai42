"""A tool whose function takes ``**extra: T`` has an open root object, advertised and honoured.

The platform builds its tools from the function itself: declared keyword parameters become the
root's properties and a trailing ``**extra: T`` admits every undeclared key of type ``T``, so
``run_tool`` keeps such a key and refuses one of the wrong type, loudly. ``*args`` cannot be
named in a JSON object and is refused when the tool is built.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
from tai42_kit.utils.data.json_schema_util import json_schema_to_pydantic_model

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.adapters.input_root import input_root
from tai42_skeleton.tools.binding.schema import _derive_output_schema
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from ..._fakes.mcp_surface import clean_server

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


def test_an_open_root_tool_advertises_and_keeps_its_undeclared_keys() -> None:
    async def run() -> tuple[dict[str, Any], Any]:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def collect(*, a: str, **extra: int) -> dict[str, Any]:
                """Returns what it received."""
                return {"a": a, **extra}

            parameters = (await app.tools.get_tool("collect")).parameters
            result = await app.tools.run_tool("collect", {"a": "x", "k": 1})
            with pytest.raises(ToolArgumentsRefusedError) as excinfo:
                await app.tools.run_tool("collect", {"a": "x", "k": "s"})
            refused = excinfo.value.__cause__
            assert isinstance(refused, ValidationError)
            assert refused.errors()[0]["loc"][-1] == "k"
            return parameters, result

    parameters, result = asyncio.run(run())
    assert parameters["properties"] == {"a": {"type": "string"}}
    assert parameters["additionalProperties"] == {"type": "integer"}
    assert result == {"a": "x", "k": 1}


def test_a_tool_taking_star_args_is_refused_when_built() -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            def spread(*args: int) -> int:
                """Sums its arguments."""
                return sum(args)

            with pytest.raises(TaiValidationError, match=r"\*args"):
                app.tools.tool(force=True)(spread)

    asyncio.run(run())


class _Out(BaseModel):
    total: int


def test_the_output_schema_of_an_open_root_function_is_derived() -> None:
    def total(*, a: int, **extra: int) -> _Out:
        return _Out(total=a + sum(extra.values()))

    schema = _derive_output_schema(total)

    assert schema is not None
    assert schema["properties"] == {"total": {"type": "integer"}}


def test_the_extra_values_type_of_an_open_root_is_read_without_its_named_union_field() -> None:
    fields: dict[str, Any] = {"block": ("Block", ...)}
    extra_values: dict[str, Any] = {"__pydantic_extra__": (dict[str, int], Field(init=False))}
    root = create_model("PostArguments", __config__=ConfigDict(extra="allow"), **extra_values, **fields)
    root.model_rebuild(_types_namespace={"Block": str | int})
    untyped = create_model("Untyped", __config__=ConfigDict(extra="allow"), **fields)

    assert input_root(root, "post").extra_type is int
    assert input_root(untyped, "post").extra_type is Any


def test_the_extra_values_type_of_a_root_built_from_a_schema_is_read() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "additionalProperties": {"type": "integer"},
    }

    root = input_root(json_schema_to_pydantic_model(schema, "Post"), "post")

    assert set(root.fields) == {"a"}
    assert root.extra_type is int
