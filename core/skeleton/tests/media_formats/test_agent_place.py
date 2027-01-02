"""The agent template as a kind of place: its rows, and the save of its lines alone."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

import pytest
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    AgentTemplateBody,
    AgentTemplateOwnership,
    StoredFolder,
)
from tai42_contract.versioning.models import ActiveVersion

from tai42_skeleton.app.conversion_place_kinds import register_platform_conversion_place_kinds
from tai42_skeleton.media_formats import places
from tai42_skeleton.media_formats.places import ConversionPlaceKind, conversion_place_kind
from tai42_skeleton.operations import versioning_gate as gate_module
from tai42_skeleton.operations.errors import ConflictError, NotSupportedError
from tai42_skeleton.operations.sessions import template_reads, template_writes
from tai42_skeleton.sessions.template_store import AgentTemplateStore, agent_template_store

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from ..versioning.conftest import FakeVersioningPg

_PDF_TO_TEXT = ConversionLine(from_format="application/pdf", to_format="text/plain")
_CSV_TO_TEXT = ConversionLine(from_format="text/csv", to_format="text/plain")

_BODY = AgentTemplateBody(
    kind="neutral",
    instructions="be brief",
    tools=["docs_*"],
    skills=[StoredFolder(name="help", item="helper", version="1.2.0", source="helper", files=["helper/a.md"])],
    kind_folders=[StoredFolder(name="notes", source="notes", files=["notes/n.md"])],
    kind_settings={"depth": 2},
    conversions=[_PDF_TO_TEXT],
)


@pytest.fixture
def agents(monkeypatch: pytest.MonkeyPatch) -> ConversionPlaceKind:
    """The kind ``agents`` as the platform registers it."""
    monkeypatch.setattr(places, "_KINDS", {})
    register_platform_conversion_place_kinds()
    kind = conversion_place_kind("agents")
    assert kind is not None
    return kind


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on; every role reads agents; every owner's standing reads live."""
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)


async def _agent(name: str, owner: str, body: AgentTemplateBody = _BODY, **ownership: Any) -> None:
    await agent_template_store().create(name, body, AgentTemplateOwnership(owner=owner, **ownership))


def test_the_kind_names_the_templates_own_list_and_save(agents: ConversionPlaceKind) -> None:
    assert agents.kind is AGENT_TEMPLATE_KIND
    assert agents.list_operation is template_reads.list_agents
    assert agents.save_operation is template_writes.save_agent_version
    assert agents.save_name_argument == "name"


@pytest.mark.usefixtures("versioning_pg", "gate_on")
async def test_the_list_holds_the_templates_the_caller_reads_with_their_active_lines(
    agents: ConversionPlaceKind,
) -> None:
    await _agent("mine", "alice")
    await _agent("plain", "alice", AgentTemplateBody(kind="neutral", instructions=""))
    await _agent("published", "bob", visibility="shared", shared_with="*")
    await _agent("theirs", "bob")
    await agent_template_store().save_version("mine", _BODY.model_copy(update={"conversions": [_CSV_TO_TEXT]}))

    with bound_caller_identity("alice"):
        rows = await agents.list_in_reach()

    assert [(row.name, row.ownership.owner, list(row.conversions), row.target) for row in rows] == [
        ("mine", "alice", [_CSV_TO_TEXT], None),
        ("plain", "alice", [], None),
        ("published", "bob", [_PDF_TO_TEXT], None),
    ]


async def test_a_deployment_with_no_skeleton_database_lists_none(
    agents: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(template_reads, "component_store_configured", lambda _component: False)
    assert await agents.list_in_reach() == []


async def test_a_save_with_no_skeleton_database_is_refused_as_the_templates_own_save_is(
    agents: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_module, "component_store_configured", lambda _component: False)
    with pytest.raises(NotSupportedError):
        await agents.write_lines("assistant", [])


@pytest.mark.usefixtures("versioning_pg", "gate_on")
@pytest.mark.parametrize("lines", [[_CSV_TO_TEXT, _PDF_TO_TEXT], []], ids=["other lines", "no line"])
async def test_the_save_makes_a_version_with_the_lines_changed_and_the_rest_as_it_was(
    agents: ConversionPlaceKind, lines: list[ConversionLine]
) -> None:
    await _agent("assistant", "alice")

    with bound_caller_identity("alice"):
        written = await agents.write_lines("assistant", lines)

    assert (written.name, written.ownership.owner, list(written.conversions)) == ("assistant", "alice", lines)
    version, body = await agent_template_store().active("assistant")
    assert version == 2
    assert body == _BODY.model_copy(update={"conversions": lines})
    first = await agent_template_store().version("assistant", 1)
    assert first.body["conversions"] == [_PDF_TO_TEXT.model_dump()]


@pytest.mark.usefixtures("gate_on")
async def test_the_save_reads_and_writes_the_template_under_its_record_s_lock(
    agents: ConversionPlaceKind, versioning_pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _agent("assistant", "alice")
    versioning_pg.executed.clear()
    locked: list[tuple[str, list[str]]] = []

    async def lock(_conn: object, kind: str, names: Collection[str]) -> None:
        assert versioning_pg.executed == []
        locked.append((kind, list(names)))

    monkeypatch.setattr("tai42_skeleton.ownership.record_lock.lock_owned_records", lock)
    with bound_caller_identity("alice"):
        await agents.write_lines("assistant", [])

    assert locked == [("agents", ["assistant"])]
    assert versioning_pg.executed != []


@pytest.mark.usefixtures("gate_on")
@pytest.mark.parametrize("name", ["published", "absent"])
async def test_a_template_that_is_not_the_caller_s_and_a_name_none_holds_are_refused_alike(
    agents: ConversionPlaceKind, versioning_pg: FakeVersioningPg, name: str
) -> None:
    await _agent("published", "bob", visibility="shared", shared_with="*")

    with (
        bound_caller_identity("alice"),
        pytest.raises(RecordOutOfReachError, match=rf"^agent {name} is not yours or does not exist$"),
    ):
        await agents.write_lines(name, [])

    assert [document["name"] for document in versioning_pg.documents] == ["published"]
    assert len(versioning_pg.versions) == 1


@pytest.mark.usefixtures("versioning_pg", "ownership_gate_off", "acting_deployment")
async def test_a_version_saved_meanwhile_is_refused_and_stands(
    agents: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _agent("assistant", "alice")
    meanwhile = _BODY.model_copy(update={"instructions": "be thorough"})
    read = AgentTemplateStore.active_version

    async def read_before_another_save(store: AgentTemplateStore, name: str) -> ActiveVersion[AgentTemplateBody]:
        active = await read(store, name)
        await store.save_version(name, meanwhile)
        return active

    with monkeypatch.context() as patched:
        patched.setattr(AgentTemplateStore, "active_version", read_before_another_save)
        with pytest.raises(ConflictError, match=r"^version 1 of agent assistant is no longer the active one$"):
            await agents.write_lines("assistant", [])

    assert await agent_template_store().active("assistant") == (2, meanwhile)
    assert len(await agent_template_store().versions("assistant")) == 2
