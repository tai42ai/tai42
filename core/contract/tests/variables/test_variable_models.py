"""The variable's record: the law of its name, and a secret's text carried by neither the record nor the view."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.ownership import OwnershipLevel
from tai42_contract.variables import VARIABLE_KIND, Variable, VariableView

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _variable(**fields: Any) -> Variable:
    return Variable.model_validate(
        {
            "name": "REGION",
            "owner": "alice",
            "value": "north",
            "secret": False,
            "created_at": NOW,
            "updated_at": NOW,
            **fields,
        }
    )


def test_the_kind_is_a_team_thing():
    assert VARIABLE_KIND.level is OwnershipLevel.TEAM
    assert (VARIABLE_KIND.key, VARIABLE_KIND.noun.one, VARIABLE_KIND.noun.many) == (
        "variables",
        "variable",
        "variables",
    )


@pytest.mark.parametrize("name", ["A", "API_KEY_2", "X" * 64])
def test_a_lawful_name_is_kept(name: str):
    assert _variable(name=name).name == name


@pytest.mark.parametrize("name", ["", "region", "2A", "_A", "A-B", "É", "REGION\n", "X" * 65])
def test_an_unlawful_name_is_refused_with_the_law(name: str):
    with pytest.raises(ValidationError, match=re.escape(f"variable name {name} must match ^[A-Z][A-Z0-9_]{{0,63}}$")):
        _variable(name=name)


def test_a_plain_value_is_kept_as_typed():
    assert _variable(value=" two\nlines ").value == " two\nlines "
    assert _variable(value="").value == ""


@pytest.mark.parametrize(("secret", "value"), [(True, "text"), (False, None)])
def test_the_value_is_null_exactly_on_a_secret(secret: bool, value: str | None):
    with pytest.raises(ValidationError, match="value is null exactly where the variable is secret"):
        _variable(secret=secret, value=value)


@pytest.mark.parametrize(("secret", "value"), [(True, None), (False, "north")])
def test_the_view_carries_the_record_and_whose_it_is_and_no_key(secret: bool, value: str | None):
    variable = _variable(secret=secret, value=value)

    told = {"has_value": not secret, "owner_display_name": "Alice"}

    view = VariableView.model_validate({**variable.model_dump(), **told})

    assert view.model_dump() == {**variable.model_dump(exclude={"runs_as", "runs_as_fingerprint"}), **told}
