"""The rename gate's referee union and the ``GET /referees`` preview door, driven at
the operations layer.

A registered referee (a plugin holder, or a platform-internal wiring surface) whose
answer for the OLD name is non-empty BLOCKS the rename with a 409 that NAMES the holder;
empty answers let the rename proceed; a referee that RAISES fails the rename loudly and
the rename is never applied. The preview door returns the SAME union — the referencing
presets (the preset-body leg) plus every registered referee's holders. A successful
rename MOVES the tool_meta overlay of the preset and of each of its branch tools.

The registered referees here stand in for the union's provider leg; the platform-internal
referees' own live-reference behavior is pinned directly in
``tests/tools/test_rename_referees.py``. Generic fixtures only (echo / alerts).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.presets import PresetBody
from tai42_contract.tools import ReferenceHolder
from tai42_kit.clients.impl.postgres import PostgresClient

import tai42_skeleton.versioning.store as store_module
from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.binding.surface import remove_surface_tool

from .._fakes.caller_reach import bound_caller, level_route
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS
from ..versioning.conftest import FakeVersioningPg


@pytest.fixture(autouse=True)
def _ownership_gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's own principal owns every preset this module writes, as with access control off."""
    set_ownership_gate(monkeypatch, enable=False)


_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {
            "title": "fx",
            "module": "tests.presets._fixtures",
            "include": ["weather", "echo"],
        }
    ],
    "agents": [{"title": "ag", "module": "tests.routers._authoring_fixtures", "include": ["authorable_agent"]}],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


# -- fixtures ----------------------------------------------------------------


@pytest.fixture
def pg(monkeypatch) -> FakeVersioningPg:
    fake = FakeVersioningPg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        if client_cls is not PostgresClient:
            raise AssertionError(f"unexpected client_cls in fake: {client_cls!r}")
        yield fake

    monkeypatch.setattr(store_module, "client_ctx", fake_client_ctx)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    return fake


@pytest.fixture(autouse=True)
def _reset_preset_registry():
    """Tear down every runtime-registered / quarantined preset after each test — the
    singleton ``PresetManager`` outlives one ``app_context``."""
    yield
    mgr = instance.app.preset_manager

    async def _clear() -> None:
        for name in list(mgr.registered_names()):
            await mgr.remove(name)
        provider = instance.app._fast_mcp.local_provider
        for tool in list(await provider.list_tools()):
            remove_surface_tool(instance.app._fast_mcp, tool.name)

    asyncio.run(_clear())
    for name in list(mgr.quarantined_names()):
        mgr.drop_quarantine(name)


@pytest.fixture(autouse=True)
def _isolate_rename_seam_registries():
    """The referee collection lives on the app singleton and is re-armed with the
    platform-internal referees on each ``start()``; the rename cascades live beside it.
    Clear both after every test so a test-registered provider never leaks into another
    suite that does not re-boot."""
    yield
    instance.app._rename_referee_registry.reset()
    instance.app._rename_cascade_registry.reset()


async def _create(name: str, base_tool: str = "echo", **over: Any) -> None:
    await preset_ops.create_preset(
        name=name,
        base_tool=base_tool,
        description=over.get("description", "d"),
        fixed_kwargs=over.get("fixed_kwargs", {}),
        extensions=over.get("extensions", []),
        output_schema=over.get("output_schema"),
    )


async def _seed_body(name: str, base_tool: str, fixed_kwargs: dict[str, Any]) -> None:
    body = PresetBody(base_tool=base_tool, description="d", fixed_kwargs=fixed_kwargs, extensions=[])
    await instance.app.versioning.store.create("preset", name, body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS)


_SCHEDULE_HOLDER = ReferenceHolder(kind="schedule", tag="schedules", name="echo", summary="schedule 'echo' fires it")


async def _echo_holder(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {name: [_SCHEDULE_HOLDER] for name in names}


async def _no_holders(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {}


async def _boom_referee(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    raise RuntimeError("referee store unreadable")


# -- facet seam (through a live app) ------------------------------------------


def test_facet_registers_lists_and_rejects_duplicate(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_echo_holder)
            # The gate/preview consume the collection through this same accessor.
            assert instance.app.tools.rename_referees() == [_echo_holder]
            # A double registration of the same provider is a loud bug, never a silent
            # duplicate consult.
            with pytest.raises(ValueError, match="already registered"):
                instance.app.tools.register_rename_referee(_echo_holder)

    asyncio.run(run())


# -- registered referee blocks / proceeds / raises ---------------------------


@pytest.mark.usefixtures("admin_caller")
def test_registered_referee_nonempty_blocks_rename_and_names_holder(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_echo_holder)
            await _create("alerts")

            with pytest.raises(ConflictError, match="cannot be renamed") as ei:
                await preset_ops.rename_preset(name="alerts", new_name="alerts2")
            # The 409 NAMES the holder the referee reported, and carries it.
            assert ei.value.message == (
                "preset 'alerts' cannot be renamed — held by:\n"
                "- schedule 'echo' fires it\n"
                "update those references first"
            )
            assert ei.value.extra == {"holders": [_SCHEDULE_HOLDER.model_dump()]}
            # The rename was not applied — the preset stays live under its old name.
            assert instance.app.preset_manager.is_registered("alerts")
            assert not instance.app.preset_manager.is_registered("alerts2")

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_referee_holding_a_branch_of_the_preset_blocks_rename(pg) -> None:
    asked: list[frozenset[str]] = []

    relay = ReferenceHolder(kind="hook", tag="hooks", name="relay", summary="hook 'relay' targets it")

    async def _branch_holder(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asked.append(names)
        return {name: [relay] for name in names if name == "alerts_exta"}

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_branch_holder)
            # A rename of ``alerts`` also renames its ``alerts_exta`` branch tool, so a holder of
            # that branch is stranded by the rename and must block it.
            await _create("alerts", extensions=[["exta"]])

            preview = await preset_ops.preset_referees(name="alerts", action="rename")
            assert preview == {"action": "rename", "holders": [relay.model_dump()]}
            with pytest.raises(ConflictError, match="cannot be renamed") as ei:
                await preset_ops.rename_preset(name="alerts", new_name="alerts2")
            assert "hook 'relay' targets it" in str(ei.value)
            # The referee is asked once per gather, for the preset and its branch together.
            assert asked == [frozenset({"alerts", "alerts_exta"})] * 2
            assert instance.app.preset_manager.is_registered("alerts")
            assert "alerts_exta" in await instance.app.tools.get_tools()

    asyncio.run(run())


def test_empty_referee_answers_let_rename_proceed(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_no_holders)
            await _create("alerts")

            result = await preset_ops.rename_preset(name="alerts", new_name="alerts2")
            assert result["renamed_from"] == "alerts"
            assert result["name"] == "alerts2"
            assert instance.app.preset_manager.is_registered("alerts2")
            assert not instance.app.preset_manager.is_registered("alerts")

    asyncio.run(run())


def test_referee_that_raises_fails_rename_loudly(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_boom_referee)
            await _create("alerts")

            # The referee's exception propagates — never swallowed into a silent proceed.
            with pytest.raises(RuntimeError, match="referee store unreadable"):
                await preset_ops.rename_preset(name="alerts", new_name="alerts2")
            # And the rename never happened: the old binding is intact, the new absent.
            assert instance.app.preset_manager.is_registered("alerts")
            assert not instance.app.preset_manager.is_registered("alerts2")
            assert (await instance.app.presets.store.get_preset("alerts")).name == "alerts"

    asyncio.run(run())


# -- preview door returns the union ------------------------------------------


@pytest.mark.usefixtures("admin_caller")
def test_preview_door_returns_union_of_presets_and_referees(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_echo_holder)
            # The preset-body leg: another preset whose active body composes ``leaf``.
            await _seed_body("leaf", "weather", {"units": "v"})
            await _seed_body("composer", "authorable_agent", {"tool_names": ["leaf"]})

            holders = (await preset_ops.preset_referees(name="leaf", action="rename"))["holders"]
            # The full union: the referencing preset (preset-body leg) PLUS the registered
            # referee's holder.
            assert holders == [
                holder_kinds.PRESET.holder(name="composer", summary="preset 'composer'").model_dump(),
                _SCHEDULE_HOLDER.model_dump(),
            ]

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_the_rename_preview_consults_no_cascade(pg) -> None:
    async def _boom_cascade(_old: str, _new: str) -> None:
        raise RuntimeError("a preview must not re-key")

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_echo_holder)
            instance.app.tools.register_rename_cascade(_boom_cascade)
            await _create("alerts")

            preview = await preset_ops.preset_referees(name="alerts", action="rename")
            assert preview == {"action": "rename", "holders": [_SCHEDULE_HOLDER.model_dump()]}

    asyncio.run(run())


def test_the_preview_reports_exactly_the_holders_the_rename_gate_refuses_on(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_echo_holder)
            await _seed_body("leaf", "weather", {"units": "v"})
            await _seed_body("composer", "authorable_agent", {"tool_names": ["leaf"]})

            preview = await preset_ops.preset_referees(name="leaf", action="rename")
            with pytest.raises(ConflictError) as ei:
                await preset_ops.rename_preset(name="leaf", new_name="leaf2")
            assert ei.value.extra == {"holders": preview["holders"]}

    asyncio.run(run())


def test_a_referee_answering_anything_but_holders_fails_the_rename_naming_it(pg) -> None:
    async def _strings(names: frozenset[str]) -> dict[str, list[str]]:
        return {name: ["a plain line"] for name in names}

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_strings)  # type: ignore[arg-type]
            await _create("alerts")

            with pytest.raises(TypeError, match=r"_strings answered \{'alerts': \['a plain line'\]\}"):
                await preset_ops.rename_preset(name="alerts", new_name="alerts2")
            with pytest.raises(TypeError, match="a referee answers a dict from asked tool names"):
                await preset_ops.preset_referees(name="alerts", action="rename")
            assert instance.app.preset_manager.is_registered("alerts")
            assert not instance.app.preset_manager.is_registered("alerts2")

    asyncio.run(run())


async def _unasked_key(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {"never-asked": [_SCHEDULE_HOLDER]}


async def _non_string_key(_names: frozenset[str]) -> dict[Any, list[ReferenceHolder]]:
    return {7: [_SCHEDULE_HOLDER]}


@pytest.mark.parametrize(("referee", "answered"), [(_unasked_key, "'never-asked'"), (_non_string_key, "7")])
def test_a_referee_answering_a_name_it_was_not_asked_fails_the_rename_naming_it(
    pg, referee: Any, answered: str
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(referee)
            await _create("alerts")

            with pytest.raises(TypeError, match=rf"{referee.__name__} answered \{{{answered}: "):
                await preset_ops.rename_preset(name="alerts", new_name="alerts2")
            with pytest.raises(TypeError, match=r"for \['alerts'\]; a referee answers a dict from asked tool names"):
                await preset_ops.preset_referees(name="alerts", action="rename")
            assert instance.app.preset_manager.is_registered("alerts")

    asyncio.run(run())


# -- the caller's view of the holders ------------------------------------------

_WIDGET_HOLDER = ReferenceHolder(
    kind="widget", tag="widgets", name="secret-widget", summary="widget 'secret-widget' composes it"
)
_WIDGET_COUNT = ReferenceHolder(
    kind="widget", tag="widgets", name="widgets", locator={"count": 1}, summary="widget: 1 not readable with your role"
)


async def _widget_holder(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {name: [_WIDGET_HOLDER] for name in names}


def _rename_and_preview(
    monkeypatch: pytest.MonkeyPatch, grants: dict[str, str]
) -> tuple[ConflictError, dict[str, Any]]:
    async def run() -> tuple[ConflictError, dict[str, Any]]:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            instance.app.tools.register_rename_referee(_widget_holder)
            await _create("alerts")
            preview = await preset_ops.preset_referees(name="alerts", action="rename")
            with pytest.raises(ConflictError) as refused:
                await preset_ops.rename_preset(name="alerts", new_name="alerts2")
            assert instance.app.preset_manager.is_registered("alerts")
            return refused.value, preview

    with level_route("widgets"), bound_caller(monkeypatch, grants):
        return asyncio.run(run())


def test_a_holder_under_a_tag_the_role_cannot_read_is_a_count_in_the_rename_refusal_and_preview(
    pg, monkeypatch
) -> None:
    refused, preview = _rename_and_preview(monkeypatch, {"presets": "write"})
    assert str(refused) == (
        "preset 'alerts' cannot be renamed — held by:\n"
        "- widget: 1 not readable with your role\n"
        "ask someone with access to 'widgets' to update those references first"
    )
    assert refused.extra == {"holders": [_WIDGET_COUNT.model_dump()]}
    assert preview == {"action": "rename", "holders": [_WIDGET_COUNT.model_dump()]}
    assert "secret-widget" not in str(refused) + repr(preview)


def test_a_holder_under_a_tag_the_role_reads_is_named_in_the_rename_refusal_and_preview(pg, monkeypatch) -> None:
    refused, preview = _rename_and_preview(monkeypatch, {"presets": "write", "widgets": "read"})
    assert str(refused) == (
        "preset 'alerts' cannot be renamed — held by:\n"
        "- widget 'secret-widget' composes it\n"
        "update those references first"
    )
    assert preview == {"action": "rename", "holders": [_WIDGET_HOLDER.model_dump()]}


# -- tool_meta moves on a successful rename ----------------------------------


def test_tool_meta_moves_on_successful_rename(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # No referees object, so the rename proceeds and re-keys the overlay.
            instance.app._rename_referee_registry.reset()
            await _create("alerts")
            await instance.app.tool_meta.store.upsert_meta(
                "alerts", display_name="Alerts", folder_id=None, tags=["x"], hidden=None
            )

            await preset_ops.rename_preset(name="alerts", new_name="alerts2")

            moved = await instance.app.tool_meta.store.get_meta("alerts2")
            assert moved is not None
            assert moved.display_name == "Alerts"
            assert moved.tags == ["x"]
            # The overlay no longer sits under the old name.
            assert await instance.app.tool_meta.store.get_meta("alerts") is None

    asyncio.run(run())


def test_tool_meta_of_each_branch_moves_on_successful_rename(pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._rename_referee_registry.reset()
            await _create("alerts", extensions=[["exta"]])
            meta = instance.app.tool_meta.store
            await meta.upsert_meta("alerts_exta", display_name="Branch", folder_id=None, tags=["b"], hidden=True)
            # A ghost row already under the new branch name is never inherited.
            await meta.upsert_meta("alerts2_exta", display_name="Ghost", folder_id=None, tags=[], hidden=None)

            await preset_ops.rename_preset(name="alerts", new_name="alerts2")

            moved = await meta.get_meta("alerts2_exta")
            assert moved is not None
            assert (moved.display_name, moved.tags, moved.hidden) == ("Branch", ["b"], True)
            assert await meta.get_meta("alerts_exta") is None

    asyncio.run(run())
