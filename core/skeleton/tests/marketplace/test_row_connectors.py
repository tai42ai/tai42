"""The refusal of a ``tools`` row of an item that declares a connector, when the row names none.

Driven with neutral specs: an item ships a connector (``connector:``) or uses one another item
ships (``uses_connector:``); a row is an item's where a call of one of the item's tools can
resolve to it: the nearest row at or above the item's module, or a row whose module lies under
the item's.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.plugins import PluginItem, PluginSpec

from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.manifest_patch import apply_provides
from tai42_skeleton.marketplace.provides import declared_connector_id
from tai42_skeleton.marketplace.row_connectors import refuse_tools_rows_missing_their_connector

from ._specs import make_spec, tool_item

_CONNECTOR = "relay_line"
_REFUSAL = (
    "manifest: tools row 'relay' (module relay.tools) names no connector; "
    f"its item relay declares connector {_CONNECTOR}: set connector: {_CONNECTOR}"
)


def _shipped_connector(connector_id: str = _CONNECTOR) -> dict[str, Any]:
    return {
        "id": connector_id,
        "category": "other",
        "ways": [
            {
                "id": "key",
                "label": "Paste a key",
                "credential": {
                    "kind": "form",
                    "fields": [{"key": "api_key", "label": "API key", "target": "header", "secret": True}],
                },
            }
        ],
    }


def _shipping_item(name: str = "relay", module: str = "relay.tools") -> dict[str, Any]:
    return {**tool_item(module=module, name=name), "connector": _shipped_connector()}


def _using_item(name: str = "relay", module: str = "relay.tools") -> dict[str, Any]:
    return {**tool_item(module=module, name=name), "uses_connector": _CONNECTOR}


def _spec(*items: dict[str, Any]) -> PluginSpec:
    return make_spec(namespace="acme", name="relay", package="acme-relay", provides=list(items))


def _manifest(*rows: dict[str, Any]) -> Manifest:
    return Manifest.model_validate({"tools": list(rows)})


def test_a_row_of_an_item_shipping_a_connector_without_the_key_is_refused_naming_row_and_connector() -> None:
    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(
            _manifest({"title": "relay", "module": "relay.tools"}), [_spec(_shipping_item())]
        )

    assert str(excinfo.value) == _REFUSAL


def test_a_row_of_an_item_using_a_connector_without_the_key_is_refused() -> None:
    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(
            _manifest({"title": "relay", "module": "relay.tools"}), [_spec(_using_item())]
        )

    assert str(excinfo.value) == _REFUSAL


def test_the_row_the_installer_writes_passes() -> None:
    spec = _spec(_shipping_item(), _using_item(name="relay_send", module="relay.send"))
    document: dict[str, Any] = {}
    apply_provides(document, spec)

    refuse_tools_rows_missing_their_connector(Manifest.model_validate(document), [spec])


def test_a_row_naming_its_items_connector_passes() -> None:
    refuse_tools_rows_missing_their_connector(
        _manifest({"title": "relay", "module": "relay.tools", "connector": _CONNECTOR}), [_spec(_using_item())]
    )


def test_a_row_of_an_item_declaring_no_connector_passes() -> None:
    refuse_tools_rows_missing_their_connector(
        _manifest({"title": "relay", "module": "relay.tools"}), [_spec(tool_item(module="relay.tools", name="relay"))]
    )


def test_a_row_whose_module_is_no_items_passes() -> None:
    refuse_tools_rows_missing_their_connector(
        _manifest({"title": "local", "module": "local_tools.ping"}), [_spec(_shipping_item())]
    )


def test_a_row_under_an_items_module_is_that_items_row_by_the_nearest_parent_package() -> None:
    spec = _spec(tool_item(module="relay", name="relay_base"), _shipping_item())

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(
            _manifest({"title": "relay-ping", "module": "relay.tools.ping"}), [spec]
        )
    assert str(excinfo.value) == (
        "manifest: tools row 'relay-ping' (module relay.tools.ping) names no connector; "
        f"its item relay declares connector {_CONNECTOR}: set connector: {_CONNECTOR}"
    )

    refuse_tools_rows_missing_their_connector(_manifest({"title": "relay-other", "module": "relay.other"}), [spec])


@pytest.mark.parametrize("item", [_shipping_item(), _using_item()], ids=["ships", "uses"])
def test_a_row_above_an_items_module_is_that_items_row(item: dict[str, Any]) -> None:
    manifest = _manifest({"title": "relay", "module": "relay"})

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(manifest, [_spec(item)])

    assert str(excinfo.value) == (
        "manifest: tools row 'relay' (module relay) names no connector; "
        f"its item relay declares connector {_CONNECTOR}: set connector: {_CONNECTOR}"
    )
    assert manifest.connector_of_module("relay.tools") is None


def test_the_items_under_one_wide_row_are_named_once_with_the_row() -> None:
    manifest = _manifest({"title": "relay", "module": "relay"})
    spec = _spec(_shipping_item(), _using_item(name="relay_send", module="relay.send"))

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(manifest, [spec])

    assert str(excinfo.value) == (
        "manifest: tools row 'relay' (module relay) names no connector; "
        f"its items relay, relay_send declare connector {_CONNECTOR}: set connector: {_CONNECTOR}"
    )
    assert manifest.connector_of_module("relay.tools") is None
    assert manifest.connector_of_module("relay.send") is None


def test_one_row_of_items_declaring_different_connectors_is_refused_once_per_connector() -> None:
    other_connector = "alert_line"
    other_item = {**tool_item(module="relay.send", name="relay_send"), "connector": _shipped_connector(other_connector)}
    manifest = _manifest({"title": "relay", "module": "relay"})

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(manifest, [_spec(_shipping_item(), other_item)])

    assert str(excinfo.value) == (
        "manifest: tools row 'relay' (module relay) names no connector; "
        f"its item relay declares connector {_CONNECTOR}: set connector: {_CONNECTOR}; "
        "tools row 'relay' (module relay) names no connector; "
        f"its item relay_send declares connector {other_connector}: set connector: {other_connector}"
    )


def test_the_nearer_row_at_or_above_the_item_is_its_row() -> None:
    manifest = _manifest(
        {"title": "relay", "module": "relay"},
        {"title": "relay-tools", "module": "relay.tools", "connector": _CONNECTOR},
    )

    refuse_tools_rows_missing_their_connector(manifest, [_spec(_shipping_item())])

    assert manifest.connector_of_module("relay.tools") == _CONNECTOR


def test_a_keyed_outer_row_leaves_the_nearer_row_naming_none_refused() -> None:
    manifest = _manifest(
        {"title": "relay", "module": "relay", "connector": _CONNECTOR},
        {"title": "relay-tools", "module": "relay.tools"},
    )

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(manifest, [_spec(_shipping_item())])

    assert str(excinfo.value) == (
        "manifest: tools row 'relay-tools' (module relay.tools) names no connector; "
        f"its item relay declares connector {_CONNECTOR}: set connector: {_CONNECTOR}"
    )
    assert manifest.connector_of_module("relay.tools") is None


def test_every_offending_row_is_named_in_one_refusal() -> None:
    spec = _spec(_shipping_item(), _using_item(name="relay_send", module="relay.send"))

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        refuse_tools_rows_missing_their_connector(
            _manifest({"title": "relay", "module": "relay.tools"}, {"title": "send", "module": "relay.send"}), [spec]
        )

    assert str(excinfo.value) == (
        f"{_REFUSAL}; tools row 'send' (module relay.send) names no connector; "
        f"its item relay_send declares connector {_CONNECTOR}: set connector: {_CONNECTOR}"
    )


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_shipping_item(), _CONNECTOR),
        (_using_item(), _CONNECTOR),
        (tool_item(module="relay.tools", name="relay"), None),
    ],
    ids=["ships", "uses", "none"],
)
def test_the_connector_an_item_declares(item: dict[str, Any], expected: str | None) -> None:
    assert declared_connector_id(PluginItem.model_validate(item)) == expected
