"""A stub app that takes a sandbox provider's import-time registration, for a provider imported in-process.

A provider module registers its class on ``tai42_app`` as it is imported; outside a running app nothing is
bound there to take it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

from tai42_contract.app import tai42_app


class _StubSandboxes:
    def register_sandbox(self, cls: type) -> type:
        return cls


class _StubApp:
    def __init__(self) -> None:
        self.sandboxes = _StubSandboxes()


@contextlib.contextmanager
def sandbox_registration_taken() -> Iterator[None]:
    """Bind, for the block, a stub app whose ``register_sandbox`` takes the registration and keeps nothing."""
    with tai42_app.bound(_StubApp()):
        yield
