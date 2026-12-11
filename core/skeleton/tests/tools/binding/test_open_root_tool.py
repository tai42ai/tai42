"""A tool whose function takes ``**extra: T`` has an open root object, advertised and honoured.

The platform builds its tools from the function itself: declared keyword parameters become the
root's properties and a trailing ``**extra: T`` admits every undeclared key of type ``T``, so
``run_tool`` keeps such a key and refuses one of the wrong type, loudly. ``*args`` cannot be
named in a JSON object and is refused when the tool is built.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.schema import _derive_output_schema
from tai42_skeleton.tools.binding.surface import remove_surface_tool


@pytest.fixture(autouse=True)
def _clean_server() -> Iterator[None]:
    async def _clear() -> None:
        for tool in list(await app._fast_mcp.local_provider.list_tools()):
            remove_surface_tool(app._fast_mcp, tool.name)

    asyncio.run(_clear())
    yield
    asyncio.run(_clear())


def test_an_open_root_tool_advertises_and_keeps_its_undeclared_keys() -> None:
    async def run() -> tuple[dict[str, Any], Any]:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def collect(*, a: str, **extra: int) -> dict[str, Any]:
                """Returns what it received."""
                return {"a": a, **extra}

            parameters = (await app.tools.get_tool("collect")).parameters
            result = await app.tools.run_tool("collect", {"a": "x", "k": 1})
            with pytest.raises(ValidationError) as excinfo:
                await app.tools.run_tool("collect", {"a": "x", "k": "s"})
            assert excinfo.value.errors()[0]["loc"][-1] == "k"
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
