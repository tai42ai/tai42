"""A publication holds the tools its settings list and the sandbox profile they name."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

import pytest
from tai42_contract.publications import PublicationOwnership, PublicationSettings
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance, tool_referees
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.holders import account_end_holders
from tai42_skeleton.operations.live_config import live_judged_config
from tai42_skeleton.ownership.end_rows import RemovedNames
from tai42_skeleton.publications.bodies import empty_body
from tai42_skeleton.publications.store import publication_store

from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.owned_records import FixtureRecord, registered_records
from .._fakes.publications_pg import FakePublicationsPg
from ..tool_meta.conftest import FakeToolMetaPg

_MANIFEST = Manifest.model_validate(
    {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["echo"]}]}
)


async def _publish(name: str, **settings: str | list[str]) -> None:
    """The publication ``name``, the deployment's, with ``settings``."""
    await publication_store().create(
        name,
        empty_body("app"),
        PublicationOwnership(owner="deployment"),
        PublicationSettings.model_validate(settings),
    )


def _holder(name: str, summary: str) -> ReferenceHolder:
    return ReferenceHolder(
        kind="publication", tag="publications", name=name, summary=summary, owned_kind="publications"
    )


@pytest.mark.usefixtures("publications_pg")
async def test_each_tool_is_held_by_every_publication_that_lists_it() -> None:
    await _publish("site", tools=["echo", "echo", "unasked"])
    await _publish("docs", tools=["echo", "alerts"])
    await _publish("plain")
    assert await tool_referees._publication_referee(frozenset({"echo", "alerts", "unlisted"})) == {
        "echo": [
            _holder("docs", "publication 'docs' lists 'echo' among its tools"),
            _holder("site", "publication 'site' lists 'echo' among its tools"),
        ],
        "alerts": [_holder("docs", "publication 'docs' lists 'alerts' among its tools")],
    }


@pytest.mark.parametrize("referee", [tool_referees._publication_referee, tool_referees._publication_profile_referee])
async def test_with_no_database_no_publication_holds_anything(
    monkeypatch: pytest.MonkeyPatch,
    referee: Callable[[frozenset[str]], Awaitable[dict[str, list[ReferenceHolder]]]],
) -> None:
    monkeypatch.setattr("tai42_kit.db.component_store_configured", lambda _component: False)
    assert await referee(frozenset({"echo", "lab"})) == {}


@pytest.fixture
def presets_pg(publications_pg: FakePublicationsPg, _offline_tool_meta_store: FakeToolMetaPg) -> None:
    """The publications' Postgres with the tool overlay's tables in the same database, as a preset's writes need."""
    publications_pg.tool_meta = _offline_tool_meta_store


async def _rename(name: str) -> None:
    await preset_ops.rename_preset(name=name, new_name="renamed")


async def _delete(name: str) -> None:
    await preset_ops.delete_preset(name=name)


@pytest.mark.usefixtures("presets_pg", "ownership_gate_off", "admin_caller", presets_and_tools_removed_after.__name__)
@pytest.mark.parametrize(("action", "act"), [("rename", _rename), ("delete", _delete)])
def test_a_listed_preset_is_refused_its_rename_and_its_delete_and_the_preview_lists_the_publication(
    monkeypatch: pytest.MonkeyPatch, action: Literal["rename", "delete"], act: Callable[[str], Awaitable[None]]
) -> None:
    summary = "publication 'site' lists 'alerts' among its tools"

    async def run() -> None:
        async with instance.app.app_context(_MANIFEST):
            for name in ("alerts", "unlisted"):
                await preset_ops.create_preset(
                    name=name, base_tool="echo", description="d", fixed_kwargs={}, extensions=[], output_schema=None
                )
            await _publish("site", tools=["alerts"])
            registered_records(monkeypatch, {"publications": {"site": FixtureRecord(owner="deployment")}})

            preview = await preset_ops.preset_referees(name="alerts", action=action)
            assert preview["holders"] == [_holder("site", summary).model_dump()]
            with pytest.raises(ConflictError, match=summary):
                await act("alerts")
            assert instance.app.preset_manager.is_registered("alerts")

            await act("unlisted")
            assert not instance.app.preset_manager.is_registered("unlisted")

    asyncio.run(run())


@pytest.mark.usefixtures("publications_pg", "admin_caller", "ownership_gate_off", "process_app_bound")
async def test_a_profile_an_account_s_end_removes_is_held_by_the_publications_that_name_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _publish("docs", sandbox_profile="small")
    await _publish("plain", tools=["lab"])
    await _publish("site", sandbox_profile="lab")
    registered_records(monkeypatch, {"publications": {"site": FixtureRecord(owner="deployment")}})
    instance.app._delete_referee_registry.reset()
    tool_referees.register_platform_tool_referees()
    removed = RemovedNames(
        kind=SANDBOX_PROFILE_KIND.key, noun="sandbox profile", names=["lab", "unnamed"], served_names={}
    )
    assert await account_end_holders([removed], own=(), live_judged_config=live_judged_config) == {
        (SANDBOX_PROFILE_KIND.key, "lab"): [_holder("site", "publication 'site' runs under sandbox profile 'lab'")]
    }
