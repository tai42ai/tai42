"""The callable an extension is handed for the tool it wraps."""

import functools
import inspect
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from fastmcp.tools.function_tool import FunctionTool
from tai42_contract.retry import FailureState, failure_state, note_failure_state

from tai42_skeleton.tools.binding.schema import _declaring_function, _resolved_signature

logger = logging.getLogger(__name__)


def _listed(returned: Any) -> Any:
    return list(returned) if isinstance(returned, Iterator) else returned


@contextmanager
def _called_by_an_extension() -> Iterator[None]:
    """A call of the tool an extension wraps: where that was never reached, whether the extension acted is not known."""
    try:
        yield
    finally:
        if failure_state() is FailureState.NEVER_REACHED:
            note_failure_state(FailureState.NOT_KNOWN)


async def _read(returned: Any) -> Any:
    with _called_by_an_extension():
        if inspect.isawaitable(returned):
            returned = await returned
        return _listed(await FunctionTool._materialize_generator(returned))


def _annotations(signature: inspect.Signature) -> dict[str, Any]:
    declared = {name: param.annotation for name, param in signature.parameters.items()}
    declared["return"] = signature.return_annotation
    return {name: hint for name, hint in declared.items() if hint is not inspect.Signature.empty}


def handed_callable(func: Callable[..., Any]) -> Callable[..., Any]:
    """``func`` as an extension is handed it: its hints resolved to types, an iterator it returns read into a list.

    Where one hint does not resolve, every hint is as written. A plain function stays plain: an extension may run one
    on a worker thread. One that returns an awaitable or an async generator returns an awaitable of what that gives.
    Where it notes that it was never reached, the extension's own call is noted as not known.
    """

    @functools.wraps(func)
    async def read_async(*args: Any, **kwargs: Any) -> Any:
        return await _read(func(*args, **kwargs))

    @functools.wraps(func)
    def read(*args: Any, **kwargs: Any) -> Any:
        with _called_by_an_extension():
            returned = func(*args, **kwargs)
            if inspect.isawaitable(returned) or inspect.isasyncgen(returned):
                return _read(returned)
            return _listed(returned)

    declaring = _declaring_function(func)
    is_async = inspect.iscoroutinefunction(declaring) or inspect.isasyncgenfunction(declaring)
    handed = read_async if is_async else read
    # A copy: an extension may write to the hints it is handed, and these are the tool's.
    handed.__annotations__ = dict(getattr(declaring, "__annotations__", {}))
    try:
        # A branch built with makefun lives in makefun's namespace, where a hint left as a string names nothing.
        signature = _resolved_signature(func)
    except Exception:
        # The tool is served or refused as without an extension: its own registration reads every hint its schemas need.
        logger.debug("the hints of %r do not resolve and are handed as written", func, exc_info=True)
        return handed
    handed.__signature__ = signature  # pyright: ignore[reportAttributeAccessIssue] - inspect reads it off any callable; a function's type does not state it
    handed.__annotations__ = _annotations(signature)
    return handed
