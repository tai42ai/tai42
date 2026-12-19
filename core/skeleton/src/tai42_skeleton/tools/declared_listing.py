"""The span of an in-process tool listing, which shows each tool's output schema as the tool declares it.

Such a listing (``ToolBinding.get_tools``) runs the server's whole middleware chain, so every in-process reader sees a
tool's schema shaped as the server shapes it for any client (``$ref`` inlined); the MCP edge reads the span to add its
park markers only on an MCP ``tools/list``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_declared_schema_listing: ContextVar[bool] = ContextVar("tai42_declared_schema_listing", default=False)


@contextmanager
def declared_schema_listing() -> Iterator[None]:
    """Arm, for its span, a tool listing that keeps every pausing tool's declared output schema."""
    token = _declared_schema_listing.set(True)
    try:
        yield
    finally:
        _declared_schema_listing.reset(token)


def in_declared_schema_listing() -> bool:
    """Whether the listing under way keeps every pausing tool's declared output schema."""
    return _declared_schema_listing.get()


__all__ = ["declared_schema_listing", "in_declared_schema_listing"]
