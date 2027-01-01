"""The run a terminal failure names: the same through both of its types and across a process seam."""

from __future__ import annotations

import pickle

import pytest

from tai42_contract.interactions import RunFailed, RunTerminalFailed

_OUTCOME = {"reason": "down"}


def test_a_terminal_failure_names_no_run_by_default():
    assert RunTerminalFailed(_OUTCOME).run_delivery_id is None
    assert RunFailed(outcome=_OUTCOME).run_delivery_id is None


@pytest.mark.parametrize("run", ["rd-2", None])
def test_the_run_a_failure_names_survives_the_raise_the_value_and_the_seams_between(run: str | None):
    raised = pickle.loads(pickle.dumps(RunTerminalFailed(_OUTCOME, run_delivery_id=run)))  # noqa: S301 - the bytes are this line's own pickle of the failure
    value = RunFailed(outcome=raised.outcome, reply=raised.reply, run_delivery_id=raised.run_delivery_id)
    read = RunFailed.model_validate_json(value.model_dump_json())
    again = RunTerminalFailed(read.outcome, reply=read.reply, run_delivery_id=read.run_delivery_id)

    assert (again.outcome, again.reply, again.run_delivery_id) == (_OUTCOME, None, run)
