"""The kit's markers: one name per fact, and the facts each object carries."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox import PRESENCE_MARKER, ComputeMarkers, DiskMarkers, EnvironmentMarkers, way_hosts_of

from .seam_provider import seam_spec


def test_the_markers_of_a_session_s_compute_are_its_row_s_and_its_spec_s() -> None:
    markers = ComputeMarkers.of_session(
        workspace_key="ws-1",
        row_id="sbx-1",
        spec=seam_spec(network="internal"),
        way_hosts=("192.0.2.1", "2001:db8::1"),
    )

    assert markers.as_text() == {
        "tai42.sandbox": "1",
        "tai42.sandbox.workspace": "ws-1",
        "tai42.sandbox.row": "sbx-1",
        "tai42.sandbox.durability": "persistent",
        "tai42.sandbox.network": "internal",
        "tai42.sandbox.way_hosts": "192.0.2.1,2001:db8::1",
    }
    assert (markers.key, markers.owner) == ("ws-1", "workspace ws-1")


def test_a_compute_with_no_row_and_no_way_host_carries_neither_marker() -> None:
    markers = ComputeMarkers(workspace_key="ws-1", row_id=None, durability="ephemeral", network="none")

    assert markers.as_text() == {
        "tai42.sandbox": "1",
        "tai42.sandbox.workspace": "ws-1",
        "tai42.sandbox.durability": "ephemeral",
        "tai42.sandbox.network": "none",
    }


@pytest.mark.parametrize("way_hosts", [(), ("192.0.2.1",), ("192.0.2.1", "2001:db8::1")])
def test_the_way_hosts_an_object_carries_read_back_as_its_markers_wrote_them(way_hosts: tuple[str, ...]) -> None:
    markers = ComputeMarkers.of_session(workspace_key="ws-1", row_id="sbx-1", spec=seam_spec(), way_hosts=way_hosts)

    assert way_hosts_of({"team": "relay", **markers.as_text()}) == way_hosts


@pytest.mark.parametrize(
    "markers",
    [
        ComputeMarkers(
            workspace_key="ws-1", row_id="sbx-1", durability="persistent", network="internal", way_hosts=("192.0.2.1",)
        ),
        ComputeMarkers(workspace_key="ws-1", row_id=None, durability="ephemeral", network="none"),
    ],
    ids=["every-marker", "no-row-no-way-host"],
)
def test_the_markers_of_a_compute_read_back_from_their_text(markers: ComputeMarkers) -> None:
    assert ComputeMarkers.from_text({"team": "relay", **markers.as_text()}, carrier="the object o-1") == markers


_EPHEMERAL = {
    "tai42.sandbox": "1",
    "tai42.sandbox.workspace": "ws-1",
    "tai42.sandbox.durability": "ephemeral",
    "tai42.sandbox.network": "none",
}


@pytest.mark.parametrize(
    "text",
    [
        {name: value for name, value in _EPHEMERAL.items() if name != "tai42.sandbox.workspace"},
        {name: value for name, value in _EPHEMERAL.items() if name != "tai42.sandbox.network"},
        {**_EPHEMERAL, "tai42.sandbox.durability": "kept"},
    ],
    ids=["no-key", "no-network", "unknown-durability"],
)
def test_a_text_that_does_not_hold_a_computes_markers_is_refused_naming_its_carrier(text: dict[str, str]) -> None:
    with pytest.raises(SandboxError, match=r"^the object o-1 does not carry the kit's markers of a compute: "):
        ComputeMarkers.from_text(text, carrier="the object o-1")


def test_the_presence_marker_is_its_name_with_its_value_and_reads_only() -> None:
    assert dict(PRESENCE_MARKER) == {"tai42.sandbox": "1"}
    with pytest.raises(TypeError):
        PRESENCE_MARKER["tai42.sandbox"] = "0"  # pyright: ignore[reportIndexIssue] - the refused write is the test


def test_a_durable_disk_carries_its_presence_its_key_and_its_durability() -> None:
    assert DiskMarkers(workspace_key="ws-1").as_text() == {
        "tai42.sandbox": "1",
        "tai42.sandbox.workspace": "ws-1",
        "tai42.sandbox.durability": "persistent",
    }


def test_an_environment_object_carries_its_presence_and_its_key_alone() -> None:
    markers = EnvironmentMarkers(cache_key="sha256:abc")

    assert markers.as_text() == {"tai42.sandbox": "1", "tai42.sandbox.environment": "sha256:abc"}
    assert (markers.key, markers.owner) == ("sha256:abc", "prepared environment sha256:abc")


def test_a_marker_outside_the_contracts_words_is_refused() -> None:
    with pytest.raises(ValidationError):
        ComputeMarkers.model_validate(
            {"workspace_key": "ws-1", "row_id": None, "durability": "ephemeral", "network": "lan"}
        )
