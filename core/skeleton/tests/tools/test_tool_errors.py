"""A tool body's platform refusal as the tool error of its words."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.errors import OperationError

from tai42_skeleton.tools.tool_errors import refusals_as_tool_errors, tool_error_words


class _RefusedError(OperationError):
    status = 409


def test_a_refusal_inside_the_block_is_raised_as_the_tool_error_of_its_words():
    with pytest.raises(ToolError) as caught, refusals_as_tool_errors():
        raise _RefusedError("widget w-1 is disabled")
    assert str(caught.value) == "widget w-1 is disabled"
    assert isinstance(caught.value.__cause__, _RefusedError)


def test_any_other_failure_inside_the_block_is_raised_as_itself():
    with pytest.raises(RuntimeError, match="kaboom"), refusals_as_tool_errors():
        raise RuntimeError("kaboom")


def test_a_platform_refusal_answers_its_own_words():
    assert tool_error_words(_RefusedError("widget w-1 is disabled")) == "widget w-1 is disabled"


def test_a_tool_error_raised_from_a_platform_refusal_answers_its_own_words():
    busy = ToolError("widget w-1 is busy")
    busy.__cause__ = _RefusedError("widget w-1 is disabled")
    assert tool_error_words(busy) == "widget w-1 is busy"


def test_a_tool_error_with_no_refusal_behind_it_answers_its_own_words():
    assert tool_error_words(ToolError("widget w-1 is full")) == "widget w-1 is full"


def test_any_other_failure_has_no_tool_error_words():
    assert tool_error_words(RuntimeError("kaboom")) is None
