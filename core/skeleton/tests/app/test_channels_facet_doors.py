"""The channels facet declares each channel's door, ``channel:<name>``, with the one row every channel's door takes.

``register`` declares it beside the channel; a route module's ``declare_door`` before the leaf's
``register`` yields the same one declaration. The owner is the plugin whose packaged spec lies beside
the declaring module, else that module's top-level package.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.channels import ChannelDelivery, SendOutcome
from tai42_contract.doors import DoorDeclaration
from tai42_contract.plugins import PluginItem, PluginItemKind, PluginSpec
from tai42_kit import doors
from tai42_kit.doors import registry as door_registry

from tai42_skeleton.app.channels_facet import ChannelsFacet
from tai42_skeleton.channels.registry import ChannelRegistry

from .._fakes.addressing_channels import DeliverOnlyChannel


class _ProbeChannel(DeliverOnlyChannel):
    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        return self.outcome(delivery, [])


_ProbeChannel.__module__ = "acme_channel_probe.register"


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


def test_the_owner_is_the_plugin_packaged_beside_the_channels_module(
    facet: ChannelsFacet, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = PluginSpec(
        spec_version=1,
        namespace="acme",
        name="channel-probe",
        package="acme-channel-probe",
        version="1.0.0",
        description="a channel plugin with no routes",
        license="MIT",
        contract=">=2,<3",
        categories=["utilities"],
        provides=[
            PluginItem(
                kind=PluginItemKind.CHANNEL,
                name="probe",
                module="acme_channel_probe.register",
                description="a route-less channel",
            )
        ],
    )
    monkeypatch.setattr("tai42_skeleton.app.channels_facet.packaged_spec_for_module", lambda module: spec)
    facet.declare_door("probe", "acme_channel_probe.inbound")
    facet.register("probe", _ProbeChannel())
    assert doors.lookup_door_staged("channel:probe") == _row("acme/channel-probe")


def test_the_owner_beside_no_packaged_spec_is_the_declaring_module_top_level_package(
    facet: ChannelsFacet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tai42_skeleton.app.channels_facet.packaged_spec_for_module", lambda module: None)
    facet.declare_door("probe", "acme_channel_probe.routes.inbound")
    assert doors.lookup_door_staged("channel:probe").owner == "acme_channel_probe"
