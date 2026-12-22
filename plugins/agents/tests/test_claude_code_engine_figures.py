"""A result's figures, and the running total its cost is counted from."""

from __future__ import annotations

from typing import Any

import pytest
from claude_agent_sdk import ResultMessage

from tai42_agents.claude_code.engine.figures import ConversationCost, Figures, saved_total


def _result(total: float | None = None, usage: dict[str, Any] | None = None) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="a",
        total_cost_usd=total,
        usage=usage,
    )


def _costs(cost: ConversationCost, *totals: float | None) -> list[float | None]:
    return [cost.figures_of(_result(total)).cost_usd for total in totals]


def test_the_input_is_everything_counted_as_input() -> None:
    usage = {
        "input_tokens": 1,
        "cache_creation_input_tokens": 20,
        "cache_read_input_tokens": 300,
        "output_tokens": 7,
    }
    assert ConversationCost().figures_of(_result(0.5, usage)) == Figures(
        input_tokens=321, output_tokens=7, cost_usd=0.5
    )


def test_a_member_the_usage_lacks_counts_nothing() -> None:
    figures = ConversationCost().figures_of(_result(None, {"input_tokens": 4, "cache_read_input_tokens": None}))
    assert figures == Figures(input_tokens=4, output_tokens=0, cost_usd=None)


def test_a_result_that_reports_nothing_has_no_figures() -> None:
    assert ConversationCost().figures_of(_result()) == Figures(input_tokens=None, output_tokens=None, cost_usd=None)


def test_a_cost_is_what_the_result_added_to_the_total() -> None:
    assert _costs(ConversationCost(), 1.0, 1.5, 1.5) == [1.0, 0.5, 0.0]


def test_a_total_below_the_one_before_is_none_and_counts_from_nothing() -> None:
    assert _costs(ConversationCost(), 2.0, 0.0, None, 2.5) == [2.0, None, None, 0.5]


def test_a_resumed_conversation_counts_from_its_saved_total() -> None:
    cost = ConversationCost()
    cost.resume([{"type": "cost-state", "totalCostUSD": 3.0}])
    assert _costs(cost, 3.25) == [0.25]


def test_a_resumed_conversation_that_saved_none_counts_from_zero() -> None:
    cost = ConversationCost()
    _costs(cost, 5.0)
    cost.resume([{"type": "user"}])
    assert _costs(cost, 0.5) == [0.5]


def test_a_cleared_conversation_counts_from_zero() -> None:
    cost = ConversationCost()
    _costs(cost, 5.0)
    cost.reset()
    assert _costs(cost, 0.5) == [0.5]


@pytest.mark.parametrize("malformed", [None, "4", True])
def test_the_last_well_formed_total_is_the_saved_one(malformed: object) -> None:
    transcript = [
        {"type": "cost-state", "totalCostUSD": 1},
        {"type": "cost-state", "totalCostUSD": 2.5},
        {"type": "cost-state", "totalCostUSD": malformed},
        {"type": "cost-state"},
        {"type": "user", "totalCostUSD": 9},
    ]
    assert saved_total(transcript) == 2.5
