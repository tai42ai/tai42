"""The attachments read's row: what of the attached template it tells, and a template that is gone."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.states import StateAttachmentRow

PROGRAM: dict[str, Any] = {
    "name": "open_items",
    "purpose": "input",
    "description": "The open items.",
    "params": ["limit"],
    "writes": [],
}
ATTACHED: dict[str, Any] = {
    "owner": "alice",
    "enabled": True,
    "description": "Tracks items.",
    "reads": "programs",
    "programs": [PROGRAM],
    "declarations_schema": {"type": "object"},
    "close_input_schema": None,
}
ROW: dict[str, Any] = {
    "state": "alerts",
    "template": "planner",
    "path": ["planner"],
    "parameters": {"limit": 3},
    "declarations": {"items": []},
    "attached": ATTACHED,
}


def test_a_row_round_trips_with_what_binds_of_its_template():
    assert StateAttachmentRow.model_validate(ROW).model_dump(mode="json") == ROW


def test_a_row_whose_template_is_gone_says_so():
    assert StateAttachmentRow.model_validate({**ROW, "attached": None}).attached is None
    with pytest.raises(ValidationError, match="attached"):
        StateAttachmentRow.model_validate({name: value for name, value in ROW.items() if name != "attached"})


@pytest.mark.parametrize(
    "attached",
    [
        {**ATTACHED, "programs": [{**PROGRAM, "jq": "."}]},
        {**ATTACHED, "schema": {"type": "object"}},
        {**ATTACHED, "reconcile": {}},
    ],
)
def test_a_row_carries_no_text_of_its_template(attached: dict[str, Any]):
    with pytest.raises(ValidationError, match="Extra inputs"):
        StateAttachmentRow.model_validate({**ROW, "attached": attached})
