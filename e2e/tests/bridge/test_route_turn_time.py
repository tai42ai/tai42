"""The time of a turn on a tool route that has no conversion lines, the message with a PDF.

The case drives the stack through its API alone, so ``TAI_E2E_TARGET`` runs it against a deployment of any version,
and the times of two versions are read beside each other. The time stands in the run's report.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.keys import mint_admin_key
from tai42_e2e.stack import TaiStack

from ._conversion_route_support import TIMED_ROUTE, median_turn_ms, recording_tool_route

pytestmark = pytest.mark.needs("kind:identity", "kind:storage", "probe-tools")


async def test_the_time_of_a_turn_on_a_route_without_lines(
    access_controlled_doors_stack: TaiStack,
    uniq: Callable[[str], str],
    record_property: Callable[[str, object], None],
) -> None:
    root = access_controlled_doors_stack.api()
    runs_as, token = await mint_admin_key(root, uniq, scopes=["*"])
    api = root.with_token(token)
    route, _probe = await recording_tool_route(api, uniq, runs_as, **TIMED_ROUTE)

    record_property("turn_without_lines_ms", await median_turn_ms(api, route))
