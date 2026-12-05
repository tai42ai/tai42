"""The channels facet declares each channel's door, ``channel:<name>``, with the one row every channel's door takes.

``register`` declares it beside the channel; a route module's ``declare_door`` before the leaf's
``register`` yields the same one declaration. The owner is the plugin the active mount binding names,
else the top-level package of the declaring module.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.channels import ChannelDelivery, SendOutcome
from tai42_contract.doors import DoorDeclaration
from tai42_kit import doors
from tai42_kit.doors import registry as door_registry

from tai42_skeleton.app.channels_facet import ChannelsFacet
from tai42_skeleton.app.mount_map import MountBinding, bind_module
from tai42_skeleton.channels.registry import ChannelRegistry

from .._fakes.addressing_channels import DeliverOnlyChannel


class _ProbeChannel(DeliverOnlyChannel):
    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        return self.outcome(delivery, [])


_ProbeChannel.__module__ = "acme_channel_probe.register"

_BINDING = MountBinding(owner_ref="acme/channel-probe", item_name="probe", base="channels/probe", declared_routes=())


def _row(owner: str) -> DoorDeclaration:
    return DoorDeclaration(
        name="channel:probe",
        identity="record",
        thread="session",
        may_start=("tool-run", "model-call"),
        studio_page="conversations",
        owner=owner,
    )


@pytest.fixture(autouse=True)
def _staged_doors() -> Iterator[None]:
    """Declarations land in a staged generation, dropped after the test."""
    doors.begin_staging()
    yield
    doors.abort_staging()


@pytest.fixture
def facet() -> ChannelsFacet:
    return ChannelsFacet(cast("Any", SimpleNamespace(_channel_registry=ChannelRegistry())))


def test_register_declares_the_channel_door_with_its_row(facet: ChannelsFacet) -> None:
    facet.register("probe", _ProbeChannel())
    assert facet.names() == ["probe"]
    assert doors.lookup_door_staged("channel:probe") == _row("acme_channel_probe")


def test_declare_door_then_register_hold_one_declaration(facet: ChannelsFacet) -> None:
    facet.declare_door("probe", "acme_channel_probe.inbound")
    facet.register("probe", _ProbeChannel())
    staged = door_registry._DOORS.write_target()  # pyright: ignore[reportPrivateUsage]
    assert [name for name in staged if name.startswith("channel:")] == ["channel:probe"]
    assert doors.lookup_door_staged("channel:probe") == _row("acme_channel_probe")


def test_the_owner_under_a_mount_binding_is_the_binding_plugin(facet: ChannelsFacet) -> None:
    with bind_module(_BINDING):
        facet.declare_door("probe", "acme_channel_probe.inbound")
        facet.register("probe", _ProbeChannel())
    assert doors.lookup_door_staged("channel:probe") == _row("acme/channel-probe")


def test_the_owner_with_no_binding_is_the_declaring_module_top_level_package(facet: ChannelsFacet) -> None:
    facet.declare_door("probe", "acme_channel_probe.routes.inbound")
    assert doors.lookup_door_staged("channel:probe").owner == "acme_channel_probe"
