"""Oracles for the version-write doors: save-version schema / store branches,
rollback target-body validation, the version-tags gates, and their write validator."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_kit.utils.data import JqProgramError, run_jq_first

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import bind_internal_identity
from tai42_skeleton.operations import NotFoundError
from tai42_skeleton.operations import presets as preset_ops

from ..._fakes.binding_save_seam import admit_every_state
from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.jq_owner_views import serve_owner_views
from .conftest import _create, _manifest

_PDF_TO_TEXT = ConversionLine(from_format="application/pdf", to_format="text/plain")
_CSV_TO_TEXT = ConversionLine(from_format="text/csv", to_format="text/plain")
_PDF_TWICE = [_PDF_TO_TEXT, ConversionLine(from_format="application/pdf", to_format="text/csv")]
_TWICE_REFUSED = "application/pdf is converted by two lines: a place has one line per from-format"

# -- save_version: schema branch + store errors ------------------------------


def test_save_version_schema_error_400(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("s", fixed_kwargs={"units": "v"})
            with pytest.raises(preset_ops.BadRequestError, match="object schema"):
                await preset_ops.save_version(
                    name="s",
                    output_schema={"type": "string"},
                )

    asyncio.run(run())


def test_save_version_store_not_found_404(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("s", fixed_kwargs={"units": "v"})

            async def boom(self, *a, **k):
                raise PresetNotFoundError("s")

            monkeypatch.setattr(type(instance.app.presets.store), "save_version", boom)
            with pytest.raises(NotFoundError, match="not found"):
                await preset_ops.save_version(
                    name="s",
                    fixed_kwargs={"units": "z"},
                )

    asyncio.run(run())


# -- rollback: target-body schema branch -------------------------------------


def test_rollback_target_schema_error_400(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("r", fixed_kwargs={"units": "v"})
            await preset_ops.save_version(
                name="r",
                fixed_kwargs={"units": "w"},
            )

            real_get_version = instance.app.presets.store.get_version

            async def poisoned(self, name, version):
                row = await real_get_version(name, version)
                # Present the target version with a non-object output schema so the
                # rollback's pre-commit validation rejects it (400), never re-points.
                body = PresetBody.model_validate(row.body)
                poisoned_body = body.model_copy(update={"output_schema": {"type": "string"}}).model_dump()
                return SimpleNamespace(body=poisoned_body)

            monkeypatch.setattr(type(instance.app.presets.store), "get_version", poisoned)
            with pytest.raises(preset_ops.BadRequestError, match="object schema"):
                await preset_ops.rollback_preset(name="r", version=1)

    asyncio.run(run())


def test_rollback_target_bind_error_400(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("rb", fixed_kwargs={"units": "v"})

            real_get_version = instance.app.presets.store.get_version

            async def poisoned(self, name, version):
                row = await real_get_version(name, version)
                body = PresetBody.model_validate(row.body)
                # A baked key the base tool does not accept fails the dry-run bake (400).
                poisoned_body = body.model_copy(update={"fixed_kwargs": {"not_a_param": 1}}).model_dump()
                return SimpleNamespace(body=poisoned_body)

            monkeypatch.setattr(type(instance.app.presets.store), "get_version", poisoned)
            with pytest.raises(preset_ops.BadRequestError, match="cannot bind"):
                await preset_ops.rollback_preset(name="rb", version=1)

    asyncio.run(run())


# -- version tags: bad version + store-less 501 ------------------------------


def test_set_version_tags_non_int_version_400(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(preset_ops.BadRequestError, match="version must be an integer"):
                await preset_ops.set_preset_version_tags(name="x", version="abc", tags=[])

    asyncio.run(run())


def test_set_version_tags_store_less_501(monkeypatch) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            with pytest.raises(
                preset_ops.NotSupportedError, match="versioned-document store is not configured"
            ) as exc_info:
                await preset_ops.set_preset_version_tags(name="x", version="1", tags=[])
            assert exc_info.value.extra["code"] == "versioning-not-configured"

    asyncio.run(run())


# -- per-base-tool write validator (save / rollback legs) --------------------


def test_save_version_rejected_by_write_validator_400(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            issues: list[str] = []

            async def validator(name, body):
                return list(issues)

            instance.app.presets.register_write_validator("weather", validator)
            await _create("w", fixed_kwargs={"units": "v"})
            issues.append("save rejected")
            with pytest.raises(preset_ops.BadRequestError) as exc_info:
                await preset_ops.save_version(
                    name="w",
                    fixed_kwargs={"units": "z"},
                )
            assert exc_info.value.message == "save rejected"

    asyncio.run(run())


def test_save_version_write_validator_sees_the_state_binding(versioning_pg, monkeypatch) -> None:
    # The save-version write validator must judge the SAME body create's does — the active
    # binding carried forward included. Otherwise a base tool whose validator inspects the
    # binding blesses a version-save that create would 400 (or the reverse).
    from tai42_contract.states import StateAttach, StateBinding
    from tai42_contract.template import TemplatedText

    admit_every_state(monkeypatch)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".x"))])
            await preset_ops.create_preset(
                name="wv",
                base_tool="weather",
                description="d",
                fixed_kwargs={"units": "v"},
                extensions=[],
                output_schema=None,
                state_binding=binding,
            )

            seen: dict[str, object] = {}

            async def validator(name, body):
                seen["state_binding"] = body.state_binding
                return []

            instance.app.presets.register_write_validator("weather", validator)
            await preset_ops.save_version(
                name="wv",
                fixed_kwargs={"units": "z"},
            )
            # A version edit carries the active binding forward, so the body the save-version
            # validator judges carries it too — never a binding-less stand-in.
            assert seen["state_binding"] is not None

    asyncio.run(run())


def test_rollback_rejected_by_write_validator_400(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            issues: list[str] = []

            async def validator(name, body):
                return list(issues)

            instance.app.presets.register_write_validator("weather", validator)
            await _create("w", fixed_kwargs={"units": "v"})
            await preset_ops.save_version(
                name="w",
                fixed_kwargs={"units": "z"},
            )
            issues.append("rollback rejected")
            with pytest.raises(preset_ops.BadRequestError) as exc_info:
                await preset_ops.rollback_preset(name="w", version=1)
            assert exc_info.value.message == "rollback rejected"

    asyncio.run(run())


def test_save_version_refuses_an_empty_combo_by_the_body_rule(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("s", fixed_kwargs={"units": "v"})
            with pytest.raises(preset_ops.BadRequestError) as caught:
                await preset_ops.save_version(
                    name="s",
                    extensions=[["exta"], []],
                )
            assert caught.value.message == (
                "invalid preset body: extensions.1: Value error, an extension combo must not be empty; "
                "a combo names at least one extension"
            )
            assert "input_value=" not in caught.value.message

    asyncio.run(run())


def test_save_version_refuses_an_explicit_blank_description_by_the_body_rule(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("s", fixed_kwargs={"units": "v"})
            with pytest.raises(preset_ops.BadRequestError) as caught:
                await preset_ops.save_version(
                    name="s",
                    description="",
                )
            assert caught.value.message == "a preset description must not be empty"
            assert (await instance.app.presets.store.get_preset("s")).active_version == 1

    asyncio.run(run())


def test_rollback_refuses_a_stored_version_with_a_blank_description_by_the_body_rule(
    versioning_pg, monkeypatch
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("r", fixed_kwargs={"units": "v"})
            await preset_ops.save_version(
                name="r",
                fixed_kwargs={"units": "w"},
            )

            real_get_version = instance.app.presets.store.get_version

            async def blank(self, name, version):
                row = await real_get_version(name, version)
                return SimpleNamespace(body={**row.body, "description": ""})

            monkeypatch.setattr(type(instance.app.presets.store), "get_version", blank)
            with pytest.raises(preset_ops.BadRequestError) as caught:
                await preset_ops.rollback_preset(name="r", version=1)
            assert caught.value.message == "a preset description must not be empty"
            assert (await instance.app.presets.store.get_preset("r")).active_version == 2

    asyncio.run(run())


def test_every_write_door_names_the_preset_to_its_write_validator(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            seen: list[tuple[str, object]] = []

            async def validator(name, body):
                seen.append((name, body.fixed_kwargs["units"]))
                return []

            instance.app.presets.register_write_validator("weather", validator)
            await preset_ops.validate_preset(name="w", base_tool="weather", fixed_kwargs={"units": "draft"})
            await _create("w", fixed_kwargs={"units": "v"})
            await preset_ops.save_version(
                name="w",
                fixed_kwargs={"units": "z"},
            )
            await preset_ops.rollback_preset(name="w", version=1)
            assert seen == [("w", "draft"), ("w", "v"), ("w", "z"), ("w", "v")]

    asyncio.run(run())


def test_the_write_validator_judges_in_the_view_of_the_preset_s_owner(versioning_pg, ownership_gate_on) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            serve_owner_views(alice='def whose: "alice";')

            async def validator(name, body):
                return [] if await run_jq_first("whose", None) == "alice" else ["not alice's"]

            instance.app.presets.register_write_validator("weather", validator)
            with bound_caller_identity("alice"):
                await _create("w", fixed_kwargs={"units": "v"})
                await preset_ops.save_version(name="w", fixed_kwargs={"units": "z"})
            async with bind_internal_identity():
                await preset_ops.save_version(name="w", fixed_kwargs={"units": "y"})
            with bound_caller_identity("bob"), pytest.raises(JqProgramError, match="whose/0 is not defined"):
                await _create("b", fixed_kwargs={"units": "v"})

    asyncio.run(run())


def test_an_unknown_fixed_name_beside_an_input_schema_is_a_400_at_every_write(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            authored = {"input_schema": {"type": "object"}, "input_map": "{city: .city}"}
            named = "fixed_kwargs names no argument of base tool 'weather': nope"
            draft = {"name": "w", "base_tool": "weather", "description": "d", "fixed_kwargs": {"nope": 1}}
            verdict = await preset_ops.validate_preset(**draft, **authored)
            assert named in str(verdict)
            with pytest.raises(preset_ops.BadRequestError, match=named):
                await preset_ops.create_preset(**draft, extensions=[], output_schema=None, **authored)
            await _create("w")
            with pytest.raises(preset_ops.BadRequestError, match=named):
                await preset_ops.save_version(name="w", fixed_kwargs={"nope": 1}, **authored)

    asyncio.run(run())


# -- a branch a version write adds starts with no display row -----------------


async def _leave_a_display_row_of_an_earlier_preset() -> None:
    """Leave the row of ``p_exta`` behind: the save drops the branch, so the delete has no branch to clear it for."""
    await _create("p", extensions=[["exta"]])
    await instance.app.tool_meta.store.merge_meta("p_exta", patch={"display_name": "Old label", "hidden": True})
    await preset_ops.save_version(name="p", extensions=[])
    await preset_ops.delete_preset(name="p")
    assert await instance.app.tool_meta.store.get_meta("p_exta") is not None


def test_a_save_that_adds_a_branch_starts_it_with_no_display_row_of_an_earlier_preset(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            meta = instance.app.tool_meta.store
            await _leave_a_display_row_of_an_earlier_preset()
            await _create("p")
            await meta.merge_meta("p", patch={"display_name": "Mine"})

            await preset_ops.save_version(name="p", extensions=[["exta"]])

            assert await meta.get_meta("p_exta") is None
            assert await instance.app.tools.has_tool("p_exta")
            # The name the preset held already keeps its row.
            own = await meta.get_meta("p")
            assert own is not None
            assert own.display_name == "Mine"

    asyncio.run(run())


def test_a_rollback_that_adds_a_branch_starts_it_with_no_display_row_of_an_earlier_preset(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _leave_a_display_row_of_an_earlier_preset()
            # The version with the branch was written under another name, so no write of ``p`` cleared the row.
            await _create("o", extensions=[["exta"]])
            await preset_ops.save_version(name="o", extensions=[])
            await preset_ops.rename_preset(name="o", new_name="p")

            await preset_ops.rollback_preset(name="p", version=1)

            assert await instance.app.tool_meta.store.get_meta("p_exta") is None
            assert await instance.app.tools.has_tool("p_exta")

    asyncio.run(run())


# -- the conversions a version holds ------------------------------------------


async def _active_conversions(name: str) -> list[ConversionLine]:
    return (await instance.app.presets.store.get_active_body(name)).conversions


def test_the_conversions_are_carried_replaced_cleared_and_rolled_back(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p", conversions=[_PDF_TO_TEXT])
            await preset_ops.save_version(name="p", description="new")
            assert await _active_conversions("p") == [_PDF_TO_TEXT]
            await preset_ops.save_version(name="p", conversions=[_CSV_TO_TEXT])
            assert await _active_conversions("p") == [_CSV_TO_TEXT]
            await preset_ops.save_version(name="p", conversions=[])
            assert await _active_conversions("p") == []
            await preset_ops.rollback_preset(name="p", version=1)
            assert await _active_conversions("p") == [_PDF_TO_TEXT]

    asyncio.run(run())


def test_every_version_read_gives_the_conversions_as_a_list(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            saved = await preset_ops.save_version(name="p", conversions=[_PDF_TO_TEXT])
            assert saved["body"]["conversions"] == [_PDF_TO_TEXT.model_dump()]
            assert (await preset_ops.get_version(name="p", version="1"))["body"]["conversions"] == []
            rows = {row["version"]: row["body"]["conversions"] for row in await preset_ops.list_versions(name="p")}
            assert rows == {1: [], 2: [_PDF_TO_TEXT.model_dump()]}

    asyncio.run(run())


def test_a_save_and_a_rollback_refuse_two_lines_of_one_from_format(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            with pytest.raises(preset_ops.BadRequestError) as caught:
                await preset_ops.save_version(name="p", conversions=_PDF_TWICE)
            assert caught.value.message == _TWICE_REFUSED

            await preset_ops.save_version(name="p", description="new")
            real_get_version = instance.app.presets.store.get_version

            async def twice(self, name, version):
                row = await real_get_version(name, version)
                return SimpleNamespace(body={**row.body, "conversions": [line.model_dump() for line in _PDF_TWICE]})

            monkeypatch.setattr(type(instance.app.presets.store), "get_version", twice)
            with pytest.raises(preset_ops.BadRequestError) as caught:
                await preset_ops.rollback_preset(name="p", version=1)
            assert caught.value.message == _TWICE_REFUSED
            assert (await instance.app.presets.store.get_preset("p")).active_version == 2

    asyncio.run(run())
