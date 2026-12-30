"""Tests for the ``output_schema`` extension's runtime validator."""

import asyncio
import threading

import pytest
from tai42_contract.secrets import SecretValue
from tai42_kit.utils.data.json_schema_util import JsonSchemaValidationError

from tai42_toolbox._internal.extensions.output_schema_validator import enforce_output_schema

pytestmark = pytest.mark.usefixtures("checking_tools")

_SCHEMA = {
    "type": "object",
    "properties": {"n": {"type": "integer"}},
    "required": ["n"],
}


def test_sync_func_conforming_result_is_handed_on():
    def tool(n: int) -> dict:
        return {"n": n}

    result = asyncio.run(enforce_output_schema(tool, "tool", (), {"n": 4}, _SCHEMA))
    assert result == {"n": 4}


def test_async_func_conforming_result_is_handed_on():
    async def tool(n: int) -> dict:
        return {"n": n}

    result = asyncio.run(enforce_output_schema(tool, "tool", (), {"n": 4}, _SCHEMA))
    assert result == {"n": 4}


def test_the_result_is_checked_as_the_answer_of_the_named_tool(checking_tools):
    asyncio.run(enforce_output_schema(lambda: {"n": 4}, "counter", (), {}, _SCHEMA))
    assert checking_tools.checked == ["counter"]


def test_mismatch_raises_loudly():
    def tool() -> dict:
        return {"n": "not-an-int"}

    with pytest.raises(JsonSchemaValidationError) as excinfo:
        asyncio.run(enforce_output_schema(tool, "tool", (), {}, _SCHEMA))
    assert excinfo.value.json_path == "$.n"


def test_a_mismatch_of_a_result_that_carries_a_secret_quotes_no_value():
    def tool() -> dict:
        return {"n": SecretValue("s3cr3t")}

    with pytest.raises(JsonSchemaValidationError, match="the value is not shown") as excinfo:
        asyncio.run(enforce_output_schema(tool, "tool", (), {}, _SCHEMA))
    assert "s3cr3t" not in str(excinfo.value)


def test_a_secret_whose_content_conforms_is_handed_on_wrapped():
    def tool() -> dict:
        return {"n": SecretValue("s3cr3t")}

    schema = {"type": "object", "properties": {"n": {"type": "string"}}}
    result = asyncio.run(enforce_output_schema(tool, "tool", (), {}, schema))
    assert isinstance(result["n"], SecretValue)


def test_the_loop_goes_on_while_a_plain_tool_blocks():
    released = threading.Event()

    def tool() -> dict:
        return {"n": 4 if released.wait(timeout=5) else "the loop was held"}

    async def run():
        asyncio.get_running_loop().call_soon(released.set)
        return await enforce_output_schema(tool, "tool", (), {}, _SCHEMA)

    assert asyncio.run(run()) == {"n": 4}
