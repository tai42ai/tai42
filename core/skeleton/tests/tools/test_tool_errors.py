"""A tool body's platform refusal as the tool error of its words."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.errors import ErrorKind, OperationError

from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.tools.run_value import ToolResultEncodingError
from tai42_skeleton.tools.tool_errors import refusal_words, refusals_as_tool_errors, typed_answer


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
    assert refusal_words("t", _RefusedError("widget w-1 is disabled")) == "widget w-1 is disabled"


def test_a_tool_error_raised_from_a_platform_refusal_answers_its_own_words():
    busy = ToolError("widget w-1 is busy")
    busy.__cause__ = _RefusedError("widget w-1 is disabled")
    assert refusal_words("t", busy) == "widget w-1 is busy"


def test_a_tool_error_with_no_refusal_behind_it_answers_its_own_words():
    assert refusal_words("t", ToolError("widget w-1 is full")) == "widget w-1 is full"


def test_any_other_failure_has_no_refusal_words():
    assert refusal_words("t", RuntimeError("kaboom")) is None


def test_a_refusal_of_the_tools_own_answer_answers_its_words_and_another_tools_has_none():
    refused = ToolResultEncodingError("t", "$.k")
    assert refusal_words("t", refused) == str(refused)
    assert refusal_words("other", refused) is None


def test_a_door_answers_a_typed_error_and_the_one_a_tool_error_was_raised_from():
    refused = _RefusedError("widget w-1 is disabled")
    assert typed_answer(refused) is refused
    with pytest.raises(ToolError) as caught, refusals_as_tool_errors():
        raise refused
    assert typed_answer(caught.value) is refused


def test_a_door_has_no_typed_answer_for_an_untyped_failure():
    chained = RuntimeError("kaboom")
    chained.__cause__ = _RefusedError("widget w-1 is disabled")
    for untyped in (ToolError("widget w-1 is full"), RuntimeError("kaboom"), chained):
        assert typed_answer(untyped) is None


class _KindOnlyRefusedError(Exception):
    """A refusal that carries a kind and no status."""

    def __init__(self, kind: ErrorKind) -> None:
        super().__init__("widget w-1 is held")
        self.__tai_error_kind__ = kind


def _raised_from(refusal: Exception) -> ToolError:
    told = ToolError(str(refusal))
    told.__cause__ = refusal
    return told


def test_a_door_answers_a_tool_error_raised_from_a_refusal_with_no_status_by_its_kind():
    answer = typed_answer(_raised_from(_KindOnlyRefusedError(ErrorKind.CONFLICT)))
    assert type(answer) is ConflictError
    assert answer.message == "widget w-1 is held"


def test_a_door_has_no_typed_answer_for_a_tool_error_of_a_kind_that_is_no_refusal():
    assert typed_answer(_raised_from(_KindOnlyRefusedError(ErrorKind.UPSTREAM_ERROR))) is None


@pytest.mark.parametrize("failure", [ValueError("bad row"), ConnectionError("no route")])
def test_a_door_has_no_typed_answer_for_a_tools_own_failure_raised_as_a_tool_error(failure: Exception):
    assert typed_answer(_raised_from(failure)) is None
