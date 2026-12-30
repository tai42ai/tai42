"""A call of a custom connector's tool reads whose the connector is once, for the gate and the resolver alike."""

from __future__ import annotations

from collections.abc import Collection
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.ownership import RecordFrame

from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.custom import reach
from tai42_skeleton.connectors.runtime import resolver
from tai42_skeleton.tools import held_names
from tai42_skeleton.tools.binding import ToolBinding
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.stage_frames import record_frames_bound

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.mounted_deployment import MountedDeployment, deployment
from .._fakes.ownership_check import admit_every_use, every_role_reads_every_feature
from ..connectors.custom._records import custom_record

pytestmark = pytest.mark.usefixtures("door_context", deployment.__name__)

_BY_URL = {"type": "mcp-url", "definition": {"url": "https://relay.example/mcp"}, "credential": {"kind": "none"}}


@pytest.fixture
def reads(deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """One entry per read of the custom connectors' ownership; nobody holds a connection of ``relay``, alice's."""
    every_role_reads_every_feature(monkeypatch)
    monkeypatch.setattr(ToolBinding, "_authorize_execution_dispatch", admit_every_use)
    deployment.hold_custom(custom_record(**_BY_URL))
    made: list[None] = []
    ownership = reach.custom_connectors_ownership

    async def counted() -> Any:
        made.append(None)
        return await ownership()

    async def none_held(_connector_id: str, _principal: str) -> list[Any]:
        return []

    monkeypatch.setattr(reach, "custom_connectors_ownership", counted)
    monkeypatch.setattr(resolver, "token_store", lambda: SimpleNamespace(usable_connections=none_held))
    return made


async def test_the_gate_and_the_resolver_share_one_read(deployment: MountedDeployment, reads: list[None]) -> None:
    async with deployment.serving():
        with bound_caller_identity("alice"):
            for calls in (1, 2):
                with pytest.raises(ConnectionRefusedByResolverError, match=r"for Relay: connect it$"):
                    await app.tools.run_tool("relay__send", {})
                assert len(reads) == calls


async def test_a_caller_out_of_reach_is_refused_by_the_gate(deployment: MountedDeployment, reads: list[None]) -> None:
    async with deployment.serving():
        with bound_caller_identity("bob"), pytest.raises(UnreachedToolError, match=r"^unknown tool: relay__send$"):
            await app.tools.run_tool("relay__send", {})
    assert len(reads) == 1


async def test_a_use_by_a_holding_records_owner_is_not_the_callers(
    deployment: MountedDeployment, reads: list[None], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def held_by_alice(_frame: RecordFrame) -> held_names.HoldingRecord:
        return held_names.HoldingRecord(custom_record(), frozenset({"relay__send"}))

    async def not_connectable(_principal: str, _asked: Collection[str]) -> set[str]:
        return set()

    monkeypatch.setattr(held_names, "_read", held_by_alice)
    monkeypatch.setattr(held_names, "check_act", admit_every_use)
    monkeypatch.setattr("tai42_skeleton.connectors.providers.connectable.connectors_through_things", not_connectable)
    async with deployment.serving():
        with (
            bound_caller_identity("bob"),
            record_frames_bound([RecordFrame(kind="presets", name="outer")]),
            pytest.raises(ConnectionRefusedByResolverError, match=r"is not yours or does not exist$"),
        ):
            await app.tools.run_tool("relay__send", {})
    assert len(reads) > 1
