"""The callable an extension is handed for the tool it wraps."""

import functools
import inspect
import logging
from collections.abc import Callable, Iterator
from typing import Any

from fastmcp.tools.function_tool import FunctionTool

from tai42_skeleton.tools.binding.schema import _resolved_signature

logger = logging.getLogger(__name__)


def _listed(returned: Any) -> Any:
    return list(returned) if isinstance(returned, Iterator) else returned


async def _read(returned: Any) -> Any:
    if inspect.isawaitable(returned):
        returned = await returned
    return _listed(await FunctionTool._materialize_generator(returned))


def handed_callable(func: Callable[..., Any]) -> Callable[..., Any]:
    """``func`` as an extension is handed it: its hints resolved to types, an iterator it returns read into a list.

    Where one hint does not resolve, every hint is as written. A plain function stays plain: an extension may run one
    on a worker thread. One that returns an awaitable or an async generator returns an awaitable of what that gives.
    """

    @functools.wraps(func)
    async def read_async(*args: Any, **kwargs: Any) -> Any:
        return await _read(func(*args, **kwargs))

    @functools.wraps(func)
    def read(*args: Any, **kwargs: Any) -> Any:
        returned = func(*args, **kwargs)
        if inspect.isawaitable(returned) or inspect.isasyncgen(returned):
            return _read(returned)
        return _listed(returned)

    handed = read_async if inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func) else read
    try:
        # A branch built with makefun lives in makefun's namespace, where a hint left as a string names nothing.
        handed.__signature__ = _resolved_signature(func)  # pyright: ignore[reportAttributeAccessIssue]
    except Exception:
        # The tool is served without this: no schema of its own reads the hint of an injected parameter, or of a
        # callable object, and any other hint that does not resolve is refused as the tool itself is registered.
        logger.debug("the hints of %r do not resolve and are handed as written", func, exc_info=True)
    return handed
