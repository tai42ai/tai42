"""A neutral wrapper, ``checks``, whose check notes each value it is given and refuses one of them."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tests.tools._checked_returns import CHECKED, REFUSED


def _check(value: Any) -> None:
    CHECKED.append(value)
    if value == REFUSED:
        raise ValueError("the check refused it")


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="checks")
def checks(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Branch ``func`` into ``<name>_checks``."""

    @functools.wraps(func)
    async def variant(*args: Any, **kwargs: Any) -> Any:
        returned = func(*args, **kwargs)
        if inspect.isawaitable(returned):
            returned = await returned
        return tai42_app.tools.checked_return(name, returned, _check)

    variant.__name__ = f"{name}_checks"
    return variant
