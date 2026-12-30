"""Test-only plain tools whose bodies block their thread."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tests.tools._blocking_marks import ENTERED, RELEASED, TOGETHER, WAIT_SECONDS


@tai42_app.tools.tool()
def held() -> dict[str, bool]:
    """Block until the test's own task on the event loop lets go."""
    ENTERED.set()
    return {"released": RELEASED.wait(WAIT_SECONDS)}


@tai42_app.tools.tool()
def together(n: int) -> int:
    """Block until four calls are inside at once."""
    TOGETHER.wait(WAIT_SECONDS)
    return n


@tai42_app.tools.tool()
def passing(released: bool) -> dict[str, bool]:
    """Return the argument."""
    return {"released": released}
