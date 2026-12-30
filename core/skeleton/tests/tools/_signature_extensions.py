"""Neutral extensions that change, restate or keep what their tool presents.

``counts`` restates its tool's return, ``presents`` presents its tool's own signature, ``keeps_name`` returns its
tool's own name, ``notes`` adds a note to the description it is handed and ``guards`` marks the function it returns
with the server library's permission check. ``passes_on`` is a wrapper that changes nothing. Three wrappers change
their tool's arguments through the callable they are handed: ``writes_hint``, ``writes_signature``,
``returns_handed``; ``drops_injected`` no longer takes the argument the server injects.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from fastmcp.tools import tool as standalone_tool
from makefun import create_function
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tests.tools._restated_returns import counted


@tai42_app.extensions.extension(kind=ExtensionKind.TRANSFORMER, name="counts")
def counts(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Branch ``func``, which returns a page, into ``<name>_counts``, which answers its row."""
    variant = counted(func)
    variant.__name__ = f"{name}_counts"
    return variant


@tai42_app.extensions.extension(kind=ExtensionKind.TRANSFORMER, name="presents")
def presents(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Branch ``func`` into ``<name>_presents``, built with makefun."""

    def impl(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    return create_function(
        func_signature=inspect.signature(func),
        func_impl=impl,
        func_name=f"{name}_presents",
        module_name=func.__module__,
    )


@tai42_app.extensions.extension(kind=ExtensionKind.TRANSFORMER, name="keeps_name")
def keeps_name(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Wrap ``func`` under the name it has."""

    @functools.wraps(func)
    def variant(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    return variant


@tai42_app.extensions.extension(kind=ExtensionKind.TRANSFORMER, name="notes")
def notes(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Branch ``func`` into one described as it is, with a note of the extension's own."""
    variant = _renamed(func, f"{name}_notes")
    variant.__doc__ = f"{description} Noted.".strip()
    return variant


@tai42_app.extensions.extension(kind=ExtensionKind.TRANSFORMER, name="guards")
def guards(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Branch ``func`` into one marked with a permission check of the server library's."""
    return standalone_tool(auth=lambda context: False)(_renamed(func, f"{name}_guards"))


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="drops_injected")
def drops_injected(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Wrap ``func`` without its argument ``factor``."""
    signature = inspect.signature(func)
    given = [param for param in signature.parameters.values() if param.name != "factor"]
    return create_function(
        func_signature=signature.replace(parameters=given),
        func_impl=lambda *args, **kwargs: func(*args, **kwargs),
        func_name=f"{name}_drops_injected",
        module_name=func.__module__,
    )


def _renamed(func: Callable[..., Any], name: str) -> Callable[..., Any]:
    @functools.wraps(func)
    def variant(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    variant.__name__ = name
    return variant


def _present_no_arguments(func: Callable[..., Any]) -> None:
    func.__signature__ = inspect.signature(func).replace(parameters=[])  # pyright: ignore[reportFunctionMemberAccess]


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="passes_on")
def passes_on(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Wrap ``func`` and change nothing."""
    return _renamed(func, f"{name}_passes_on")


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="writes_hint")
def writes_hint(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Wrap ``func`` and change every argument's hint in the ``__annotations__`` the two share."""
    variant = _renamed(func, f"{name}_writes_hint")
    variant.__annotations__.update(dict.fromkeys(inspect.signature(func).parameters, str))
    return variant


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="writes_signature")
def writes_signature(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Change the signature of ``func``, then wrap it."""
    _present_no_arguments(func)
    return _renamed(func, f"{name}_writes_signature")


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="returns_handed")
def returns_handed(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
    """Change the signature of ``func`` and return ``func`` itself under a new name."""
    _present_no_arguments(func)
    func.__name__ = f"{name}_returns_handed"
    return func
