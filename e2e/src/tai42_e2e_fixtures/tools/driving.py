"""The shared driving context manager the park/caller/door probe tools drive an ``ask`` under.

A driving probe binds a resume continuation tool around an ``ask`` that parks, so the park stores
that tool as the run's resumer under the execution identity the run's door bound. ``driving_as``
binds the continuation tool and resets it when the block exits so a driver's binding never leaks
past its ``ask``.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


@contextmanager
def driving_as(*, continuation: str) -> Iterator[None]:
    """Bind ``continuation`` as the run's resume continuation tool for the duration of the block.

    The ``ask`` runs under the identity the run's door bound (a key's, or the ``deployment``
    principal with access control off). The token is reset in ``finally``, so the binding is scoped
    to the ``ask`` and never leaks to the caller.
    """
    from tai42_contract.interactions import reset_resume_continuation_tool, set_resume_continuation_tool

    tool_token = set_resume_continuation_tool(continuation)
    try:
        yield
    finally:
        reset_resume_continuation_tool(tool_token)
