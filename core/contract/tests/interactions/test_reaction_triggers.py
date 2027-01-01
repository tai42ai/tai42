"""``reaction_triggers``: a form's triggers as plain JSON, nothing for a static form."""

from __future__ import annotations

import pytest

from tai42_contract.interactions import FormReactions, reaction_triggers

_NONE_SET: dict[str, object] = {"field_changed": [], "page_advanced": [], "submitted": False, "choices": []}


@pytest.mark.parametrize("reactions", [None, FormReactions(), FormReactions(choices=["slot"])])
def test_a_form_with_no_trigger_has_none(reactions: FormReactions | None):
    assert reaction_triggers(reactions) is None


@pytest.mark.parametrize(
    "declared",
    [
        {"field_changed": ["date"]},
        {"page_advanced": ["when"]},
        {"submitted": True},
        {"field_changed": ["date"], "page_advanced": ["when"], "submitted": True, "choices": ["slot"]},
    ],
)
def test_each_trigger_is_written_beside_the_ones_not_declared(declared: dict[str, object]):
    assert reaction_triggers(FormReactions.model_validate(declared)) == {**_NONE_SET, **declared}
