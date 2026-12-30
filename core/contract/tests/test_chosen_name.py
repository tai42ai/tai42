"""The rule of a chosen name: no ``__`` in it, no ``_`` at its end."""

from __future__ import annotations

import pytest

from tai42_contract.chosen_name import chosen_name_refusal


@pytest.mark.parametrize("name", ["acme__mail", "__acme", "acme_", "acme__"])
def test_a_name_that_would_split_twice_is_refused_naming_its_kind(name: str):
    assert chosen_name_refusal("connector", name) == f"connector name {name} must not hold __ or end in _"


@pytest.mark.parametrize("name", ["acme", "acme_mail", "_acme", "Acme-Mail"])
def test_a_name_that_splits_once_is_sound(name: str):
    assert chosen_name_refusal("connector", name) is None
