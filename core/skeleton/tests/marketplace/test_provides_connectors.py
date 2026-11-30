"""Which connectors a plugin spec's items ship."""

from __future__ import annotations

from tai42_skeleton.marketplace.provides import shipped_connector_ids

from ._specs import connector_item, make_spec, tool_item


def test_the_connector_ids_a_spec_ships_in_order() -> None:
    spec = make_spec(
        namespace="acme",
        package=None,
        contract=None,
        provides=[connector_item("kappa", discovered=True), connector_item("iota", way="form")],
    )
    assert shipped_connector_ids(spec) == ["kappa", "iota"]


def test_a_spec_without_connectors_ships_none() -> None:
    assert shipped_connector_ids(make_spec(provides=[tool_item()])) == []
