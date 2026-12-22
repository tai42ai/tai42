"""Three neutral wrappers: ``keeps`` keeps the return it was handed and reads it in full before handing it on,
``keeps_as_set`` does so and takes settings; ``iterates`` answers an iterator over the items of the return.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from pydantic_core import to_jsonable_python
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tests.tools._handed_returns import CALLER, COROUTINE_FUNCTIONS, FAILURES, RETURNS


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="keeps")
def keeps(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Branch ``func`` into ``<name>_keeps``."""
    COROUTINE_FUNCTIONS[name] = inspect.iscoroutinefunction(func)

    @functools.wraps(func)
    async def variant(*args: Any, **kwargs: Any) -> Any:
        token = CALLER.set("keeps")
        try:
            returned = func(*args, **kwargs)
            if inspect.isawaitable(returned):
                returned = await returned
        except Exception as exc:
            FAILURES.append(exc)
            raise
        finally:
            CALLER.reset(token)
        RETURNS.append(returned)
        to_jsonable_python(returned)
        return returned

    variant.__name__ = f"{name}_keeps"
    return variant


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="keeps_as_set", config_schema={"type": "object"})
def keeps_as_set(
    func: Callable[..., Any], name: str, description: str, config: dict[str, Any] | None
) -> Callable[..., Any]:
    """Branch ``func`` into ``<name>_keeps_as_set``. Accepts any settings."""
    variant = keeps(func, name, description)
    variant.__name__ = f"{name}_keeps_as_set"
    return variant


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="iterates")
def iterates(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Branch the plain ``func`` into ``<name>_iterates``."""

    @functools.wraps(func)
    def variant(*args: Any, **kwargs: Any) -> Any:
        return iter(func(*args, **kwargs))

    variant.__name__ = f"{name}_iterates"
    return variant
