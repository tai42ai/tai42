"""The dispatch-usage seam: a report lands in the armed collector, a spawned task's among it, and nowhere unarmed."""

from __future__ import annotations

import asyncio

from tai42_contract.monitoring import TokenUsage
from tai42_contract.tools import collect_dispatch_usage, report_dispatch_usage


def test_a_report_lands_in_the_armed_collector_with_a_spawned_tasks() -> None:
    async def _spawned() -> None:
        report_dispatch_usage(TokenUsage(output_tokens=2))

    async def _dispatch() -> list[TokenUsage]:
        with collect_dispatch_usage() as reported:
            report_dispatch_usage(TokenUsage(input_tokens=1))
            await asyncio.create_task(_spawned())
        return reported

    reported = asyncio.run(_dispatch())
    assert reported == [TokenUsage(input_tokens=1), TokenUsage(output_tokens=2)]


def test_a_report_with_no_collector_armed_lands_nowhere_and_the_collector_resets() -> None:
    report_dispatch_usage(TokenUsage(input_tokens=1))
    with collect_dispatch_usage() as outer:
        with collect_dispatch_usage() as inner:
            report_dispatch_usage(TokenUsage(input_tokens=2))
        report_dispatch_usage(TokenUsage(input_tokens=3))
    assert (inner, outer) == ([TokenUsage(input_tokens=2)], [TokenUsage(input_tokens=3)])
