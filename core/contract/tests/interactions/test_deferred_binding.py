"""The state binding a question keeps is one value: whole, and the same once stored."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.interactions import DeferredBinding
from tai42_contract.states import SettledAttach, SettledUpdate, StateSubject, StateUpdate
from tai42_contract.template import TemplatedText

WHOLE: dict[str, Any] = {
    "attaches": [
        SettledAttach(
            state="status",
            subject=StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1"),
            updates=[SettledUpdate(update=StateUpdate(jq=TemplatedText(content="[]")), preset="p")],
        )
    ],
    "run_input": {"x": 1},
    "door_id": "door-1",
    "run_delivery_id": "rd-1",
}


def test_a_deferred_binding_round_trips_through_json() -> None:
    deferred = DeferredBinding(**WHOLE)

    assert DeferredBinding.model_validate_json(deferred.model_dump_json()) == deferred


@pytest.mark.parametrize("missing", list(WHOLE))
def test_a_deferred_binding_with_a_part_missing_is_refused(missing: str) -> None:
    with pytest.raises(ValidationError, match=missing):
        DeferredBinding(**{field: value for field, value in WHOLE.items() if field != missing})
