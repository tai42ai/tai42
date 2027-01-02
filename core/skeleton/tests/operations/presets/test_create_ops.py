"""Oracles for the create door: the destructive projection hint, the typed store /
residual register-failure branches, the create response references, and the write validator."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.manifest import ApiToolsConfig
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets.errors import (
    PresetExistsError,
    PresetNameConflictError,
    PresetNotFoundError,
)
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tests._fakes.served_routes import routes_serving_every_operation_of

from tai42_skeleton.app import instance
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.presets import create as create_door
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.delete import delete_preset
from tai42_skeleton.operations.presets.read import get_preset, get_version, list_presets, list_versions, preset_referees
from tai42_skeleton.operations.presets.rename import rename_preset
from tai42_skeleton.operations.presets.validate import validate_preset
from tai42_skeleton.operations.presets.versions import rollback_preset, save_version, set_preset_version_tags
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .conftest import _create, _manifest, preset_stored, take_after_the_check

# -- destructive projection --------------------------------------------------


def test_destructive_preset_ops_project_with_destructive_hint() -> None:
    """The mutating preset ops carry ``destructiveHint`` when projected; the reads
    and the dry-run validate do not."""
    all_ops = (
        list_presets,
        create_preset,
        get_preset,
        list_versions,
        get_version,
        save_version,
        rollback_preset,
        rename_preset,
        delete_preset,
        preset_referees,
        validate_preset,
        set_preset_version_tags,
    )
    destructive = {
        "create_preset",
        "save_version",
        "rollback_preset",
        "rename_preset",
        "delete_preset",
        "set_preset_version_tags",
    }

    reg = OperationRegistry()
    for declared in all_ops:
        op = operation_metadata_of(declared)
        assert op.destructive is (op.name in destructive), f"{op.name} destructive={op.destructive}"
        reg.register(op)

    class _Rec:
        def __init__(self) -> None:
            self.registered: dict[str, Any] = {}

        def tool(self, *, force, name, tags, annotations, meta, tool_refs):
            self.registered[name] = annotations
            return lambda fn: fn

    class _App:
        def __init__(self) -> None:
            self.tools = _Rec()

    app = _App()
    project_operations(
        app, ApiToolsConfig(expose_destructive=True), registry=reg, routes=routes_serving_every_operation_of(reg)
    )
    for name in destructive:
        annotations = app.tools.registered[name]
        assert annotations is not None
        assert annotations.destructiveHint is True
    for name in ("list_presets", "get_preset", "validate_preset"):
        assert app.tools.registered[name] is None


# -- create: typed store errors + residual register-failure branches ---------


def test_create_store_name_conflict_maps_409(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def boom(self, *a, **k):
                raise PresetNameConflictError("weather")

            # The store view is rebuilt per access, so the seam is patched on the class.
            monkeypatch.setattr(type(instance.app.presets.store), "create_preset", boom)
            with pytest.raises(ConflictError, match=r"^weather is taken by the manifest entry fx$"):
                await _create("p", fixed_kwargs={"units": "v"})

    asyncio.run(run())


def test_create_store_exists_maps_409(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def boom(self, *a, **k):
                raise PresetExistsError("p")

            monkeypatch.setattr(type(instance.app.presets.store), "create_preset", boom)
            with pytest.raises(ConflictError, match=r"^p is taken by preset p$"):
                await _create("p", fixed_kwargs={"units": "v"})

    asyncio.run(run())


def test_create_of_a_store_present_name_keeps_its_overlay_and_409s(versioning_pg) -> None:
    """The create door on a name that is already a live preset in the STORE but not in
    THIS worker's registry — a sibling worker's create or a boot seed applier, neither of
    which fans out here. The stored name is refused BEFORE the clean-slate overlay
    cascade, so the existing preset keeps its display metadata."""

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", fixed_kwargs={"units": "v"})
            await instance.app.tool_meta.store.merge_meta("p", patch={"display_name": "Kept"})
            # Model the sibling's create: the store row stays, this worker's registration does not.
            await instance.app.preset_manager.remove("p")

            with pytest.raises(ConflictError, match=r"^p is taken by preset p$"):
                await _create("p", fixed_kwargs={"units": "v"})

            meta = await instance.app.tool_meta.store.get_meta("p")
            assert meta is not None
            assert meta.display_name == "Kept"

    asyncio.run(run())


def test_a_new_preset_and_its_branches_start_with_no_display_row_of_an_earlier_one(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            await _create("p", fixed_kwargs={"units": "v"}, extensions=[["exta"]])
            await meta.merge_meta("p_exta", patch={"display_name": "Old label", "hidden": True})
            # The save drops the branch, so the delete finds no branch bound to clear the row of.
            await save_version(
                name="p",
                extensions=[],
            )
            await delete_preset(name="p")

            await _create("p", fixed_kwargs={"units": "v"}, extensions=[["exta"]])

            assert await meta.get_meta("p") is None
            assert await meta.get_meta("p_exta") is None

    asyncio.run(run())


def test_create_register_exists_race_rolls_back_and_409(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def boom(*a, **k):
                raise PresetExistsError("p")

            monkeypatch.setattr(instance.app.preset_manager, "register", boom)
            with pytest.raises(ConflictError, match=r"^p is taken by preset p$"):
                await _create("p", fixed_kwargs={"units": "v"})
            # The store row was rolled back (HARD delete) — no stored-but-unregistered
            # preset survives.
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("p")

    asyncio.run(run())


def test_create_register_name_conflict_race_rolls_back_and_409(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def boom(*a, **k):
                raise PresetNameConflictError("p")

            monkeypatch.setattr(instance.app.preset_manager, "register", boom)
            with pytest.raises(ConflictError, match=r"^p is taken by another tool$"):
                await _create("p", fixed_kwargs={"units": "v"})

    asyncio.run(run())


def test_create_rollback_delete_failure_reraises_delete_error(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def reg_boom(*a, **k):
                raise RuntimeError("register kaput")

            async def del_boom(*a, **k):
                raise RuntimeError("delete kaput")

            monkeypatch.setattr(instance.app.preset_manager, "register", reg_boom)
            monkeypatch.setattr(type(instance.app.versioning.store), "delete", del_boom)
            # The delete failure during rollback surfaces loudly (chained from the
            # register failure), never swallowed.
            with pytest.raises(RuntimeError, match="delete kaput"):
                await _create("p", fixed_kwargs={"units": "v"})

    asyncio.run(run())


# -- create response cross-references ----------------------------------------


def test_create_returns_uses_and_updates_used_by(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # A live preset the composing create can name as a tool.
            await _create("leaf", base_tool="weather", fixed_kwargs={"units": "v"})
            created = await create_preset(
                name="composer",
                base_tool="plan_tool",
                description="d",
                fixed_kwargs={"plan": {"refs": ["leaf"]}},
                extensions=[],
                output_schema=None,
            )
            assert created["uses"] == ["leaf"]
            assert created["used_by"] == []
            rows = {r["name"]: r for r in await list_presets()}
            assert rows["leaf"]["used_by"] == ["composer"]

    asyncio.run(run())


def test_plain_create_returns_empty_references(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            created = await create_preset(
                name="plain",
                base_tool="weather",
                description="d",
                fixed_kwargs={"units": "v"},
                extensions=[],
                output_schema=None,
            )
            assert created["uses"] == []
            assert created["used_by"] == []

    asyncio.run(run())


# -- per-base-tool write validator (create leg) ------------------------------

# A base-tool plugin registers a write validator for its base tool; the preset
# write path consults it on the full body before persisting. The registry is reset
# each ``start()``, so each ``app_context`` opens with a clean one and a test
# registers a validator for the fixture ``weather`` base tool.


def test_create_rejected_by_write_validator_400(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def validator(name, body):
                return ["weather rejects this", "second reason"]

            instance.app.presets.register_write_validator("weather", validator)
            with pytest.raises(BadRequestError) as exc_info:
                await _create("w", fixed_kwargs={"units": "v"})
            # Issues verbatim, one per line, and no row persisted.
            assert exc_info.value.message == "weather rejects this\nsecond reason"
            with pytest.raises(PresetNotFoundError):
                await instance.app.presets.store.get_preset("w")

    asyncio.run(run())


def test_create_accepted_when_write_validator_passes(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def validator(name, body):
                return []

            instance.app.presets.register_write_validator("weather", validator)
            await _create("w", fixed_kwargs={"units": "v"})
            assert (await instance.app.presets.store.get_preset("w")).name == "w"

    asyncio.run(run())


def test_create_untouched_when_no_write_validator(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # No validator registered for the base tool — the write path runs ungated.
            await _create("w", fixed_kwargs={"units": "v"})
            assert (await instance.app.presets.store.get_preset("w")).name == "w"

    asyncio.run(run())


def test_create_write_validator_exception_propagates(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def validator(name, body):
                raise RuntimeError("validator kaput")

            instance.app.presets.register_write_validator("weather", validator)
            # A validator exception surfaces loudly — never swallowed, never a pass.
            with pytest.raises(RuntimeError, match="validator kaput"):
                await _create("w", fixed_kwargs={"units": "v"})

    asyncio.run(run())


# -- create: the preset body's combo rule, on every door -------------------

_EMPTY_COMBO = (
    "invalid preset body: extensions.0: Value error, an extension combo must not be empty; "
    "a combo names at least one extension"
)


def test_create_refuses_an_empty_combo_before_any_write(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            deleted: list[str] = []

            async def delete_meta(self, name: str, *, tx=None) -> None:
                deleted.append(name)

            monkeypatch.setattr(type(instance.app.tool_meta.store), "delete_meta", delete_meta)
            with pytest.raises(BadRequestError) as caught:
                await _create("p", extensions=[[]])
            assert caught.value.message == _EMPTY_COMBO
            assert deleted == []
            assert not await preset_stored("p")

    asyncio.run(run())


def test_create_refuses_a_malformed_combo_element_by_the_body_rule(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(BadRequestError) as caught:
                await _create("p", extensions=[[5]])
            assert caught.value.message == (
                "invalid preset body: extensions.0: Value error, an extension element is a non-empty "
                "extension name or a {'name', 'config'} mapping"
            )
            assert "input_value=" not in caught.value.message

    asyncio.run(run())


def test_create_refuses_a_blank_description_by_the_body_rule_before_any_write(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            deleted: list[str] = []

            async def delete_meta(self, name: str, *, tx=None) -> None:
                deleted.append(name)

            monkeypatch.setattr(type(instance.app.tool_meta.store), "delete_meta", delete_meta)
            with pytest.raises(BadRequestError) as caught:
                await _create("p", description="  ")
            assert caught.value.message == "a preset description must not be empty"
            assert deleted == []
            assert not await preset_stored("p")

    asyncio.run(run())


def test_create_refuses_a_branch_name_that_is_taken(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p_exta", fixed_kwargs={"units": "v"})

            with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
                await _create("p", fixed_kwargs={"units": "v"}, extensions=[["exta"]])

            assert not await preset_stored("p")

    asyncio.run(run())


def test_a_create_whose_branch_name_was_taken_since_its_check_is_a_conflict(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            take_after_the_check(monkeypatch, create_door, "p_exta")

            with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
                await _create("p", extensions=[["exta"]])

            assert not await preset_stored("p")
            assert not instance.app.preset_manager.is_registered("p")
            assert await preset_stored("p_exta")
            assert instance.app.preset_manager.is_registered("p_exta")

    asyncio.run(run())


def test_a_create_that_loses_a_branch_name_keeps_the_takers_display_row(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            take_after_the_check(monkeypatch, create_door, "p_exta", display_name="Taker")

            with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
                await _create("p", extensions=[["exta"]])

            taker = await meta.get_meta("p_exta")
            assert taker is not None
            assert taker.display_name == "Taker"
            assert await meta.get_meta("p") is None
            assert not await preset_stored("p")

    asyncio.run(run())


def test_a_create_whose_branch_name_another_worker_took_keeps_its_display_row(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            take_after_the_check(monkeypatch, create_door, "p_exta", display_name="Taker", bound=False)

            with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p_exta$"):
                await _create("p", extensions=[["exta"]])

            taker = await meta.get_meta("p_exta")
            assert taker is not None
            assert taker.display_name == "Taker"
            assert await meta.get_meta("p") is None
            assert not await preset_stored("p")

    asyncio.run(run())


def test_a_create_whose_name_became_a_branch_elsewhere_since_its_check_is_a_conflict(
    versioning_pg, monkeypatch
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            check = create_door.refuse_taken_name

            async def branched_since(*args: Any, **kwargs: Any) -> None:
                await check(*args, **kwargs)
                monkeypatch.setattr(create_door, "refuse_taken_name", check)
                await instance.app.presets.store.save_version("p", extensions=[["exta"]])

            monkeypatch.setattr(create_door, "refuse_taken_name", branched_since)
            with pytest.raises(ConflictError, match=r"^p_exta is taken by preset p$"):
                await _create("p_exta")

            assert not await preset_stored("p_exta")
            assert not instance.app.preset_manager.is_registered("p_exta")

    asyncio.run(run())


def test_a_create_whose_clean_slate_fails_stores_nothing_and_is_accepted_again(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):

            async def clear_fails(*_args: Any, **_kwargs: Any) -> None:
                raise RuntimeError("clear failed")

            with monkeypatch.context() as patched:
                patched.setattr(create_door, "clear_overlay_rows", clear_fails)
                with pytest.raises(RuntimeError, match=r"^clear failed$"):
                    await _create("p", extensions=[["exta"]])

            assert not await preset_stored("p")
            assert not instance.app.preset_manager.is_registered("p")

            await _create("p", extensions=[["exta"]])

            assert await preset_stored("p")
            assert instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


def test_a_mask_a_read_answered_is_refused_at_a_create_and_nothing_is_stored(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", base_tool="secret_sink", fixed_kwargs={"token": "s3kr3t-literal", "label": "one"})

            async def unregistered(_key: str) -> None:
                raise UnknownToolError("secret_sink")

            with monkeypatch.context() as patched:
                patched.setattr(instance.app.tools, "get_tool", unregistered)
                shown = (await get_preset(name="p"))["fixed_kwargs"]
            assert shown == {"token": SECRET_PLACEHOLDER, "label": SECRET_PLACEHOLDER}

            with pytest.raises(BadRequestError) as caught:
                await _create("q", base_tool="secret_sink", fixed_kwargs=shown)
            assert "/token" in caught.value.message
            assert "send the value itself" in caught.value.message
            assert not await preset_stored("q")
            assert not instance.app.preset_manager.is_registered("q")

    asyncio.run(run())


# -- the conversions a create stores ------------------------------------------


def test_create_stores_the_conversions_and_refuses_two_lines_of_one_from_format(versioning_pg) -> None:
    pdf = ConversionLine(from_format="application/pdf", to_format="text/plain")
    twice = [pdf, ConversionLine(from_format="application/pdf", to_format="text/csv")]

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", conversions=[pdf])
            assert (await instance.app.presets.store.get_active_body("p")).conversions == [pdf]
            await _create("plain")
            assert (await instance.app.presets.store.get_active_body("plain")).conversions == []

            with pytest.raises(BadRequestError) as caught:
                await _create("q", conversions=twice)
            assert caught.value.message == (
                "application/pdf is converted by two lines: a place has one line per from-format"
            )
            assert not await preset_stored("q")

    asyncio.run(run())
