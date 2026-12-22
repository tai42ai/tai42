"""The class a failure leaves a verb with, on each way out of the verb."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract import ErrorKind, error_kind
from tai42_contract.sandbox import SandboxError, SandboxSessionNotFoundError

from tai42_kit.sandbox.verb_failures import failing_as_sandbox_error


@failing_as_sandbox_error
async def _verb(outcome: object) -> object:
    """A verb."""
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


async def test_a_verb_s_result_is_returned() -> None:
    assert await _verb("done") == "done"
    assert (_verb.__name__, _verb.__doc__) == ("_verb", "A verb.")


@pytest.mark.parametrize("error", [SandboxError("failed"), SandboxSessionNotFoundError("sbx-1")])
async def test_a_sandbox_error_passes_as_it_is(error: SandboxError) -> None:
    with pytest.raises(SandboxError) as raised:
        await _verb(error)
    assert raised.value is error


@pytest.mark.parametrize(
    ("error", "text"), [(OSError("no answer"), "no answer"), (TimeoutError(), "TimeoutError()")], ids=["text", "bare"]
)
async def test_any_other_exception_is_a_failure_with_it_as_the_cause(error: Exception, text: str) -> None:
    with pytest.raises(SandboxError) as raised:
        await _verb(error)
    assert type(raised.value) is SandboxError
    assert (str(raised.value), raised.value.__cause__) == (text, error)
    assert error_kind(raised.value) is ErrorKind.UPSTREAM_ERROR


async def test_a_cancellation_passes_as_one() -> None:
    with pytest.raises(asyncio.CancelledError):
        await _verb(asyncio.CancelledError())
