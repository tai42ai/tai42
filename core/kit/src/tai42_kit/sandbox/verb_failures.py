"""The class every failure of a verb leaves it with."""

from __future__ import annotations

import functools
from collections.abc import Callable
from types import CoroutineType
from typing import Any

from tai42_contract.sandbox import SandboxError


def failing_as_sandbox_error[**P, T](
    verb: Callable[P, CoroutineType[Any, Any, T]],
) -> Callable[P, CoroutineType[Any, Any, T]]:
    """``verb``, raising any exception it meets that is no :class:`SandboxError` as one, with it as the cause.

    A :class:`SandboxError` passes with its class kept, and a cancellation as it is.
    """

    @functools.wraps(verb)
    async def run(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await verb(*args, **kwargs)
        except SandboxError:
            raise
        except Exception as error:
            raise SandboxError(str(error) or repr(error)) from error

    return run
