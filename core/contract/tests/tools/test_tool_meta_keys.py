"""The ``tai42/*`` keys a registrant sets in a tool's ``meta``: a wire convention FastMCP stores, so pinned."""

from __future__ import annotations

import pytest

from tai42_contract.tools import (
    TOOL_META_BADGES,
    TOOL_META_CRASH_RESUME,
    TOOL_META_HIDDEN,
    TOOL_META_PAUSES,
    TOOL_META_RUN_KIND,
    TOOL_META_TURN_TIMEOUT_SECONDS,
    UndeclarableRunKindError,
    declared_run_kind,
)


def test_tool_meta_key_values():
    assert TOOL_META_HIDDEN == "tai42/hidden"
    assert TOOL_META_BADGES == "tai42/badges"
    assert TOOL_META_CRASH_RESUME == "tai42/crash_resume"
    assert TOOL_META_PAUSES == "tai42/pauses"
    assert TOOL_META_RUN_KIND == "tai42/run_kind"
    assert TOOL_META_TURN_TIMEOUT_SECONDS == "tai42/turn_timeout_seconds"


def test_a_tool_declaring_the_model_call_run_kind_reads_as_model_call():
    assert declared_run_kind("summarize", {TOOL_META_RUN_KIND: "model-call"}) == "model-call"


@pytest.mark.parametrize("meta", [None, {}, {TOOL_META_PAUSES: True}])
def test_a_tool_declaring_no_run_kind_reads_as_none(meta: dict[str, object] | None):
    assert declared_run_kind("echo", meta) is None


@pytest.mark.parametrize("value", ["tool", "turn", "tool-run", True, None])
def test_a_declared_run_kind_outside_the_one_value_is_refused(value: object):
    with pytest.raises(UndeclarableRunKindError, match="'echo' declares meta"):
        declared_run_kind("echo", {TOOL_META_RUN_KIND: value})
