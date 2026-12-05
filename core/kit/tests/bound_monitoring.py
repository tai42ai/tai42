"""An app bound to the ``tai42_app`` handle whose active monitoring writer is a test's own."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace

from tai42_contract.app import tai42_app


@contextmanager
def bound_monitoring_writer(writer: object) -> Iterator[None]:
    """Bind, for the block, an app whose active monitoring writer is ``writer``."""
    with tai42_app.bound(SimpleNamespace(monitoring=SimpleNamespace(active=SimpleNamespace(writer=writer)))):
        yield
