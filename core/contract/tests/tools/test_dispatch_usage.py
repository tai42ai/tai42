"""The dispatch-usage seam: a report lands in the armed collector, a spawned task's among it, and nowhere unarmed."""

from __future__ import annotations

import asyncio

from tai42_contract.monitoring import TokenUsage
from tai42_contract.tools import collect_dispatch_usage, collect_nested_dispatch_usage, report_dispatch_usage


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


def test_a_nested_collectors_reports_reach_those_around_it_once_after_it_ended_too() -> None:
    first, late = TokenUsage(input_tokens=1), TokenUsage(input_tokens=2)

    async def _reported_late(ended: asyncio.Event) -> None:
        await ended.wait()
        report_dispatch_usage(late)

    async def _dispatch() -> None:
        ended = asyncio.Event()
        with collect_dispatch_usage() as hidden, collect_dispatch_usage() as outermost:
            with collect_nested_dispatch_usage() as middle:
                with collect_nested_dispatch_usage() as inner:
                    report_dispatch_usage(first)
                    task = asyncio.create_task(_reported_late(ended))
                assert (inner, middle, outermost) == ([first], [first], [first])
            ended.set()
            await task
        assert outermost == [first, late]
        assert hidden == []

    asyncio.run(_dispatch())
