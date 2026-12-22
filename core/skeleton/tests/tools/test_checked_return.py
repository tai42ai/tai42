"""An extension that checks what its tool answers reads the answer's own value and changes nothing of the answer."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastmcp import Client
from pydantic_core import to_jsonable_python
from tai42_contract.interactions import RunEnd, SuspendedInteraction
from tai42_contract.secrets import SecretValue, unwrap_secrets
from tai42_kit.utils.data.json_schema_util import JsonSchemaValidationError
from tests.tools._checked_returns import BLOCK, CHECKED, REFUSED

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.run_value import ToolResultEncodingError

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__, "door_context", "as_the_platform")

_TOOL = "returning"
_CHECKS = f"{_TOOL}_checks"
_OUTPUT_SCHEMA = f"{_TOOL}_output_schema"
_HOLDS_A = {"type": "object", "required": ["a"]}
_MANIFEST = {
    "extensions_modules": ["tests.tools._checked_return_extensions", "tai42_toolbox.extensions.output_schema"],
    "tools": [
        {
            "title": "returns",
            "module": "tests.tools._checked_return_fixtures",
            "extensions": {_TOOL: [["checks"], [{"name": "output_schema", "config": {"schema": _HOLDS_A}}]]},
        }
    ],
}
_BLOCK_JSON = to_jsonable_python(BLOCK)


@pytest.fixture(autouse=True)
def _nothing_checked_yet() -> None:
    CHECKED.clear()


def _served(body: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``body`` with the tool and its two branches served."""

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            return await body()

    return asyncio.run(run())


async def _by_run_tool(name: str, case: str) -> Any:
    return unwrap_secrets(await app.tools.run_tool(name, {"case": case}))


async def _by_a_client(name: str, case: str) -> Any:
    async with Client(app._fast_mcp) as client:
        result = await client.call_tool(name, {"case": case}, raise_on_error=False)
    return result.is_error, result.structured_content, result.content


_DOORS = pytest.mark.parametrize("door", [_by_run_tool, _by_a_client], ids=["run-tool", "mcp-client"])
_ANSWERS = [
    ("mapping", {"a": [1]}),
    ("model", {"a": 1}),
    ("result_object", {"a": [1]}),
    ("result_object_with_an_image", {"a": [1]}),
    ("image_in_a_mapping", {"a": _BLOCK_JSON}),
    ("bytes", {"a": "/w=="}),
    ("text_bytes", {"a": "aGk="}),
    ("generator_in_a_mapping", {"a": [0, 1]}),
]


@_DOORS
@pytest.mark.parametrize(
    ("case", "value"),
    [
        *_ANSWERS,
        ("image", _BLOCK_JSON),
        ("image_beside_text", [_BLOCK_JSON, "t"]),
        ("failed_lookalike", {"isError": True}),
    ],
)
def test_the_check_reads_the_value_and_the_answer_stays_the_tools_own(
    door: Callable[[str, str], Awaitable[Any]], case: str, value: Any
) -> None:
    async def body() -> None:
        assert await door(_CHECKS, case) == await door(_TOOL, case)

    _served(body)
    assert [value] == CHECKED


@_DOORS
def test_a_secret_reaches_the_check_wrapped(door: Callable[[str, str], Awaitable[Any]]) -> None:
    async def body() -> None:
        assert await door(_CHECKS, "secret") == await door(_TOOL, "secret")

    _served(body)
    [value] = CHECKED
    assert isinstance(value["a"], SecretValue)


@_DOORS
@pytest.mark.parametrize("case", ["failed_call", "failed_result_object", "parked"])
def test_a_return_that_is_no_answer_is_handed_on_unchecked(
    door: Callable[[str, str], Awaitable[Any]], case: str
) -> None:
    async def body() -> None:
        assert await door(_CHECKS, case) == await door(_TOOL, case)

    _served(body)
    assert CHECKED == []


def test_the_end_of_a_run_is_handed_on_unchecked() -> None:
    end = RunEnd(run_delivery_id="d-1", result={"a": 1})

    assert app.tools.checked_return(_TOOL, end, CHECKED.append) is end
    assert CHECKED == []


def test_a_checks_refusal_is_the_calls_failure() -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match="the check refused it"):
            await _by_run_tool(_CHECKS, "refused")
        is_error, _, [text] = await _by_a_client(_CHECKS, "refused")
        assert is_error
        assert "the check refused it" in text.text

    _served(body)
    assert [REFUSED, REFUSED] == CHECKED


def test_a_value_json_cannot_hold_is_refused_unchecked_naming_the_tool_and_the_place() -> None:
    async def body() -> None:
        with pytest.raises(ToolResultEncodingError, match=rf"tool '{_TOOL}' .* at \$\.a$"):
            await _by_run_tool(_CHECKS, "opaque")
        is_error, _, [text] = await _by_a_client(_CHECKS, "opaque")
        assert is_error
        assert f"tool '{_TOOL}' produced a result that cannot be JSON-encoded at $.a" in text.text

    _served(body)
    assert CHECKED == []


@pytest.mark.parametrize(("case", "value"), _ANSWERS)
def test_output_schema_passes_an_answer_that_matches(case: str, value: Any) -> None:
    assert _served(lambda: _by_run_tool(_OUTPUT_SCHEMA, case)) == value


def test_output_schema_hands_a_question_on() -> None:
    assert isinstance(_served(lambda: _by_run_tool(_OUTPUT_SCHEMA, "parked")), SuspendedInteraction)


def test_output_schema_refuses_an_answer_that_does_not_match() -> None:
    with pytest.raises(JsonSchemaValidationError, match="'a' is a required property"):
        _served(lambda: _by_run_tool(_OUTPUT_SCHEMA, "failed_lookalike"))
