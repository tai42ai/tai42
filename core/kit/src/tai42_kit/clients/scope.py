"""The ambient part of a pooled client's identity."""

from collections.abc import Hashable
from contextvars import ContextVar

connection_scope: ContextVar[Hashable | None] = ContextVar("connection_scope", default=None)
"""The scope pooled clients are leased, and built models kept, under; ``None`` is the scope of a caller that set none.

A lease under a scope shares its client only with leases under an equal scope, and the client is
created in a context holding the scope and nothing else of the caller's. Whoever opens connections
differently per scope sets it and reads its own value back; to the pool the value is opaque.
"""
