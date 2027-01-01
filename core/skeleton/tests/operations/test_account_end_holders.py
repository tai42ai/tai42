"""What depends on a connector an account's end removes: every holder of each tool served under it."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import mcp.types
import pytest
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.presets import PresetBody
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app.build import build_app
from tai42_skeleton.connectors.custom import kept_names, store
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.operations import holders, reference_graph
from tai42_skeleton.operations.holders import JudgedConfig, account_end_holders, served_names
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.ownership.end_rows import RemovedNames
from tai42_skeleton.tools import holder_kinds

from .._fakes.caller_reach import CALLER, bound_caller
from .._fakes.owned_records import FixtureRecord, registered_records
from ..connectors.custom._records import custom_record

RELAY = "relay_0a1b2c3d"
_BRANCH = "relay__send_later"


def _agent(name: str, tool: str) -> ReferenceHolder:
    return holder_kinds.AGENT.holder(name=name, summary=f"agent {name!r} lists {tool!r} among its tools")


async def _extending_send(_op_name: str) -> JudgedConfig:
    """The live configuration, whose tool-extensions map extends the connector's ``send`` and nothing else."""
    return JudgedConfig(presets=StoredPresets({}), settings_references=(), tool_extensions={"relay__send": [[]]})


@pytest.fixture(autouse=True)
def _relay_serves_two_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector ``relay`` serves ``read`` and ``send``, one extension branch bound off ``send``."""
    tools = [mcp.types.Tool(name=name, inputSchema={"type": "object"}) for name in ("read", "send")]
    kept = KeptListing(title=RELAY, connector_id=RELAY, tools=tools, listed_at=datetime(2026, 1, 1, tzinfo=UTC))

    async def listings(connector_id: str, *, conn: object = None) -> list[KeptListing]:
        return [kept] if connector_id == RELAY else []

    async def record(connector_id: str) -> object:
        if connector_id == "gone_0a1b2c3d":
            return None
        return custom_record(connector_id=connector_id, name=connector_id.rpartition("_")[0])

    async def referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        held = {"relay__read": "reader", _BRANCH: "sender"}
        return {tool: [_agent(agent, tool)] for tool, agent in held.items() if tool in names}

    registry = SimpleNamespace(
        branches_of=lambda tool: [_BRANCH] if tool == "relay__send" else [],
        base_of=lambda tool: "relay__send" if tool == _BRANCH else tool,
        delete_referees=lambda kind="tools": [referee] if kind == "tools" else [],
    )
    monkeypatch.setattr(holders.instance, "_app", SimpleNamespace(tools=registry, ownership=build_app().ownership))
    monkeypatch.setattr(kept_names, "read_connector_listings", listings)
    monkeypatch.setattr(store, "read_custom_connector", record)


async def test_a_connector_serves_each_of_its_kept_tools_with_the_branches_bound_off_it() -> None:
    asked = [RELAY, "bare_0a1b2c3d", "gone_0a1b2c3d"]

    assert await served_names(CUSTOM_CONNECTOR_KIND.key, asked) == {RELAY: ["relay__read", "relay__send", _BRANCH]}


async def test_what_depends_on_a_connector_is_what_holds_any_of_its_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    removed = RemovedNames(
        kind=CUSTOM_CONNECTOR_KIND.key,
        noun="connectors",
        names=[RELAY],
        served_names=await served_names(CUSTOM_CONNECTOR_KIND.key, [RELAY]),
    )
    extended = holder_kinds.TOOL_EXTENSIONS.holder(
        name="relay__send", summary="tool-extensions map entry for 'relay__send'"
    )

    owned = FixtureRecord(owner=CALLER)
    registered_records(monkeypatch, {"agents": {"reader": owned, "sender": owned}})
    with bound_caller(monkeypatch, admin=True):
        found = await account_end_holders([removed], own=(), live_judged_config=_extending_send)

    assert found == {
        (CUSTOM_CONNECTOR_KIND.key, RELAY): [_agent("reader", "relay__read"), extended, _agent("sender", _BRANCH)]
    }


async def test_a_preset_built_over_one_of_a_connector_s_tools_or_its_branch_depends_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = {
        name: PresetBody(base_tool=base, description="a relay preset", fixed_kwargs={"payload": "hi"})
        for name, base in {"reads": "relay__read", "sends-later": _BRANCH, "elsewhere": "other__read"}.items()
    }

    async def live(_op_name: str) -> JudgedConfig:
        return JudgedConfig(presets=StoredPresets(bodies), settings_references=(), tool_extensions={})

    async def composed_tools(name: str, _body: PresetBody) -> set[str]:
        return {"relay__read"} if name == "reads" else set()

    monkeypatch.setattr(reference_graph, "_preset_references", composed_tools)
    monkeypatch.setattr(holders.instance.app.tools, "delete_referees", lambda kind="tools": [])
    registered_records(
        monkeypatch, {"presets": {"reads": FixtureRecord(owner=CALLER), "sends-later": FixtureRecord(owner="another")}}
    )
    removed = RemovedNames(
        kind=CUSTOM_CONNECTOR_KIND.key,
        noun="connectors",
        names=[RELAY],
        served_names=await served_names(CUSTOM_CONNECTOR_KIND.key, [RELAY]),
    )
    with bound_caller(monkeypatch, admin=True):
        found = await account_end_holders([removed], own=(), live_judged_config=live)

    assert [holder.summary for holder in found[CUSTOM_CONNECTOR_KIND.key, RELAY]] == [
        "preset 'reads' has base tool 'relay__read'",
        "preset: 1 you may not read",
    ]
