"""The test-only tool ``returning``, which declares that it can pause and gives a named return."""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.tools import TOOL_META_PAUSES
from tests.tools._checked_returns import RETURNED


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
def returning(case: str) -> Any:
    """Return the case named ``case``."""
    return RETURNED[case]()
