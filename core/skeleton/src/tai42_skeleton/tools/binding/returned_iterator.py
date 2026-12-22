"""Reads an iterator a tool returns into the list of its items before an extension is handed the return."""

import functools
import inspect
from collections.abc import Callable, Iterator
from typing import Any

from fastmcp.tools.function_tool import FunctionTool


def _listed(returned: Any) -> Any:
    return list(returned) if isinstance(returned, Iterator) else returned


def reading_its_iterator(func: Callable[..., Any]) -> Callable[..., Any]:
    """``func`` as an extension is handed it: what it presents unchanged, an iterator it returns read into a list.

    A plain function stays plain: an extension may run one on a worker thread.
    """
    if inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func):

        @functools.wraps(func)
        async def read_async(*args: Any, **kwargs: Any) -> Any:
            returned = func(*args, **kwargs)
            if inspect.isawaitable(returned):
                returned = await returned
            return _listed(await FunctionTool._materialize_generator(returned))

        return read_async

    @functools.wraps(func)
    def read(*args: Any, **kwargs: Any) -> Any:
        return _listed(func(*args, **kwargs))

    return read
