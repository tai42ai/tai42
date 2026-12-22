"""Three neutral transformers: ``counts`` restates its tool's return, ``presents`` presents its tool's own signature,
``keeps_name`` returns its tool's own name.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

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
