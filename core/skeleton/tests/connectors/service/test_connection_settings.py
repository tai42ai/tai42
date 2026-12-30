"""A connection's own settings through their route: the shape its connector takes, what is stored, who may write."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import ConnectionSteps
from tai42_contract.ownership import RecordOutOfReachError

import tai42_skeleton.operations.connections as conn_ops
import tai42_skeleton.routers.connections as router
from tai42_skeleton.connectors.connection_steps import register_connection_steps
from tai42_skeleton.connectors.runtime.resolver import resolved_of
from tai42_skeleton.connectors.service.connection_service import start_reconnect

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.ownership_check import set_ownership_gate
from ..._http_responses import response_data, response_error
from ...access_control.conftest import FakeAccessControlPg, install_access_control_on
from ...routers._json_body_stand_in import json_body_stand_in
from ..conftest import CID, OWNER, make_form_record
from .conftest import ORIGIN, install_in_place, without_its_sign_in


class _Group(BaseModel):
    model_config = ConfigDict(extra="forbid")

    names: frozenset[str] | None = None
    max_bytes: int | None = Field(default=None, gt=0)


class _Own(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_items: int | None = Field(default=None, gt=0)
    group: _Group = _Group()


def _check(own: _Own) -> None:
    if own.max_items == 13:
        raise ValueError("13 items are never sent")


@pytest.fixture
def held(harness, http_edge):
    """The connection ``CID`` of a connector whose connections have settings of their own."""
    _, records, *_ = harness
    register_connection_steps("widgets", ConnectionSteps(connection_settings=_Own, check_connection_settings=_check))
    records[CID] = make_form_record()
    return records


async def _put(settings: Any) -> Any:
    return await router.set_connection_settings(json_body_stand_in({"settings": settings}, connection_id=CID))


async def test_the_settings_are_stored_as_given_and_served_with_the_connection(held, harness) -> None:
    before = harness[2].blobs[CID]
    answered = await _put({"max_items": 5, "group": {"names": ["a"]}})
    stored = {"max_items": 5, "group": {"names": ["a"]}}
    assert response_data(answered) == {"connection_id": CID, "settings": stored}
    record = held[CID]
    assert record.settings == stored
    assert resolved_of(record).settings == stored
    # Sealed anew, so a write that read the record before this one loses.
    assert harness[2].blobs[CID] != before
    assert record.config_values == make_form_record().config_values


async def test_a_write_replaces_all_the_connection_held(held) -> None:
    await _put({"max_items": 5})
    await _put({"group": {"max_bytes": 10}})
    assert held[CID].settings == {"group": {"max_bytes": 10}}
    assert response_data(await _put({}))["settings"] == {}
    assert held[CID].settings == {}


async def test_a_null_member_is_not_stored_and_an_empty_list_is(held) -> None:
    await _put({"max_items": None, "group": {"names": [], "max_bytes": None}})
    assert held[CID].settings == {"group": {"names": []}}


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        ({"colour": 1}, "settings are not valid for Widgets: unknown field colour"),
        ({"group": {"colour": 1}}, "settings are not valid for Widgets: unknown field group.colour"),
        ({"max_items": 0}, "settings are not valid for Widgets: max_items: Input should be greater than 0"),
        ({"max_items": 13}, "13 items are never sent"),
    ],
    ids=["unknown", "unknown-in-a-group", "out-of-bounds", "the-connector-s-rule"],
)
async def test_settings_the_connector_does_not_take_are_refused_and_nothing_is_written(
    held, settings: dict[str, Any], refusal: str
) -> None:
    await _put({"max_items": 5})
    answered = await _put(settings)
    assert (answered.status_code, response_error(answered)) == (400, refusal)
    assert held[CID].settings == {"max_items": 5}


async def test_a_body_that_is_not_the_settings_is_refused(held) -> None:
    answered = await router.set_connection_settings(json_body_stand_in({"max_items": 5}, connection_id=CID))
    assert answered.status_code == 400


async def test_a_connector_that_registered_no_shape_takes_an_empty_object_alone(harness, http_edge) -> None:
    _, records, *_ = harness
    records[CID] = make_form_record()
    answered = await _put({"max_items": 5})
    refusal = "a connection for Widgets has no settings of its own"
    assert (answered.status_code, response_error(answered)) == (400, refusal)
    assert response_data(await _put({}))["settings"] == {}


async def test_another_person_s_connection_is_out_of_reach(held, monkeypatch) -> None:
    access_control = FakeAccessControlPg()
    access_control.add_principal(OWNER)
    access_control.add_principal("user:bob")
    install_access_control_on(monkeypatch, access_control)
    set_ownership_gate(monkeypatch, enable=True)
    with bound_caller_identity("user:bob"), pytest.raises(RecordOutOfReachError):
        await conn_ops.set_connection_settings(CID, {"max_items": 5})
    assert held[CID].settings == {}


async def test_a_reconnect_keeps_the_settings(harness) -> None:
    _, records, *_ = harness
    install_in_place(without_its_sign_in())
    records[CID] = make_form_record(connector_id="acme", config_values={"token": "t1"}).rewritten(
        {"way": "token", "enabled_sub_services": ["mail"], "settings": {"max_items": 5}}
    )
    remade = await start_reconnect(connection_id=CID, way=None, fields={"token": "t2"}, return_url=None, origin=ORIGIN)
    assert isinstance(remade, ConnectionRecord)
    assert remade.config_values["token"].get_secret_value() == "t2"
    assert records[CID].settings == {"max_items": 5}
