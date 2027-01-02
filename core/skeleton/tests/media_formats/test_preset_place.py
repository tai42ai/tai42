"""The preset as a kind of place: the presets that take a file, and the save of a preset's lines alone."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.presets import PRESET_KIND

from tai42_skeleton.app import instance
from tai42_skeleton.app.conversion_place_kinds import register_platform_conversion_place_kinds
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.media_formats import places
from tai42_skeleton.media_formats.places import ConversionPlaceKind, conversion_place_kind
from tai42_skeleton.operations import caller_view as caller_view_module
from tai42_skeleton.operations.errors import ConflictError, NotSupportedError
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.ownership import share_preset
from tai42_skeleton.operations.presets.read import list_presets
from tai42_skeleton.operations.presets.versions import save_version

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.ownership_check import every_role_reads_every_feature, readable_whole
from .._fakes.preset_ownership import store_preset_body
from ..versioning.conftest import FakeVersioningPg

pytestmark = pytest.mark.usefixtures(presets_and_tools_removed_after.__name__)

_PDF_TO_TEXT = ConversionLine(from_format="application/pdf", to_format="text/plain")
_CSV_TO_TEXT = ConversionLine(from_format="text/csv", to_format="text/plain")

_MANIFEST = Manifest.model_validate(
    {
        "extensions_modules": ["tests.presets._ext_fixtures"],
        "tools": [
            {
                "title": "files",
                "module": "tests.media_formats._file_tools",
                "include": ["read_document", "read_folder", "say"],
            }
        ],
    }
)


def _takes(schema: dict[str, Any]) -> dict[str, Any]:
    """An authored input schema of the one required argument ``document``, described by ``schema``."""
    return {"type": "object", "required": ["document"], "properties": {"document": schema}}


_MARKED = {"type": "string", "x-tai42-attachment": True}


@pytest.fixture
def presets(monkeypatch: pytest.MonkeyPatch) -> ConversionPlaceKind:
    """The kind ``presets`` as the platform registers it."""
    monkeypatch.setattr(places, "_KINDS", {})
    register_platform_conversion_place_kinds()
    kind = conversion_place_kind("presets")
    assert kind is not None
    return kind


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on; every role reads presets; every owner's standing reads live."""
    every_role_reads_every_feature(monkeypatch)
    monkeypatch.setattr(caller_view_module, "readable_feature_tags", readable_whole)
    every_owner_live(monkeypatch)


async def _create(name: str, base_tool: str = "read_document", **fields: Any) -> None:
    given = {"description": "d", "fixed_kwargs": {}, "extensions": [], "output_schema": None, **fields}
    await create_preset(name=name, base_tool=base_tool, **given)


async def _names(kind: ConversionPlaceKind) -> list[str]:
    return [place.name for place in await kind.list_in_reach()]


def test_the_kind_names_the_presets_own_list_and_save(presets: ConversionPlaceKind) -> None:
    assert presets.kind is PRESET_KIND
    assert presets.list_operation is list_presets
    assert presets.save_operation is save_version
    assert presets.save_name_argument == "name"


@pytest.mark.usefixtures("versioning_pg", "ownership_gate_off")
async def test_the_list_holds_the_presets_whose_own_schema_or_base_tool_marks_a_file_at_any_depth(
    presets: ConversionPlaceKind,
) -> None:
    listed = {"type": "array", "items": {"type": "object", "properties": {"file": _MARKED}}}
    async with instance.app.app_context(_MANIFEST):
        await _create("base_argument")
        await _create("base_list_in_object", "read_folder")
        await _create("own_argument", "say", input_schema=_takes(_MARKED), input_map="{text: .document}")
        await _create("own_member_of_items", "say", input_schema=_takes(listed), input_map='{text: "t"}')
        await _create("base_marks_none", "say")
        await _create("file_is_fixed", fixed_kwargs={"document": "m-1"})
        await _create("own_marks_none", input_schema=_takes({"type": "string"}), input_map="{document: .document}")

        assert await _names(presets) == [
            "base_argument",
            "base_list_in_object",
            "own_argument",
            "own_member_of_items",
        ]


@pytest.mark.usefixtures("versioning_pg", "gate_on")
async def test_the_list_holds_the_presets_the_caller_reads_with_their_active_lines(
    presets: ConversionPlaceKind,
) -> None:
    async with instance.app.app_context(_MANIFEST):
        with bound_caller_identity("bob"):
            await _create("published", conversions=[_PDF_TO_TEXT])
            await share_preset("published", ["alice"])
            await _create("theirs")
        with bound_caller_identity("alice"):
            await _create("mine", conversions=[_PDF_TO_TEXT])
            await save_version("mine", conversions=[_CSV_TO_TEXT])
            await _create("plain")

            rows = await presets.list_in_reach()

    assert [(row.name, row.ownership.owner, list(row.conversions), row.target) for row in rows] == [
        ("mine", "alice", [_CSV_TO_TEXT], None),
        ("plain", "alice", [], None),
        ("published", "bob", [_PDF_TO_TEXT], None),
    ]


@pytest.mark.usefixtures("versioning_pg", "ownership_gate_off")
async def test_a_conflicted_preset_is_no_place_though_the_tool_that_holds_its_name_marks_a_file(
    presets: ConversionPlaceKind,
) -> None:
    async with instance.app.app_context(_MANIFEST):
        await _create("live")
        await store_preset_body("no_base", "absent_base")
        await store_preset_body("read_folder", "read_document")
        await instance.app.preset_manager.rehydrate()
        assert instance.app.preset_manager.quarantined_names() == {"no_base", "read_folder"}

        assert await _names(presets) == ["live"]


@pytest.mark.usefixtures("ownership_gate_off")
async def test_a_deployment_with_no_skeleton_database_lists_none_and_refuses_the_save(
    presets: ConversionPlaceKind,
) -> None:
    async with instance.app.app_context(_MANIFEST):
        assert await presets.list_in_reach() == []
        with pytest.raises(NotSupportedError):
            await presets.write_lines("summarise", [_PDF_TO_TEXT])


@pytest.mark.usefixtures("versioning_pg", "gate_on")
@pytest.mark.parametrize("lines", [[_CSV_TO_TEXT, _PDF_TO_TEXT], []], ids=["other lines", "no line"])
async def test_the_save_makes_a_live_version_with_the_lines_changed_and_the_rest_as_it_was(
    presets: ConversionPlaceKind, lines: list[ConversionLine]
) -> None:
    async with instance.app.app_context(_MANIFEST):
        store = instance.app.presets.store
        with bound_caller_identity("alice"):
            await _create(
                "summarise",
                description="Summarise a document",
                fixed_kwargs={"tone": "short"},
                extensions=[["exta"]],
                conversions=[_PDF_TO_TEXT],
            )
            before = await store.get_active_body("summarise")

            written = await presets.write_lines("summarise", lines)

        assert (written.name, written.ownership.owner, list(written.conversions), written.target) == (
            "summarise",
            "alice",
            lines,
            None,
        )
        after = before.model_copy(update={"conversions": lines})
        assert (await store.get_preset("summarise")).active_version == 2
        assert await store.get_active_body("summarise") == after
        assert instance.app.preset_manager.get_spec("summarise") == after
        first = await store.get_version("summarise", 1)
        assert first.body["conversions"] == [_PDF_TO_TEXT.model_dump()]


@pytest.mark.usefixtures("gate_on")
async def test_a_preset_that_is_not_the_caller_s_and_a_name_none_holds_are_refused_alike(
    presets: ConversionPlaceKind, versioning_pg: FakeVersioningPg
) -> None:
    async with instance.app.app_context(_MANIFEST):
        with bound_caller_identity("bob"):
            await _create("published")
            await share_preset("published", "*")
        stored = len(versioning_pg.versions)

        with bound_caller_identity("alice"):
            for name in ("published", "absent"):
                with pytest.raises(RecordOutOfReachError, match=rf"^preset {name} is not yours or does not exist$"):
                    await presets.write_lines(name, [_PDF_TO_TEXT])

        assert len(versioning_pg.versions) == stored
        assert (await instance.app.presets.store.get_active_body("published")).conversions == []


@pytest.mark.usefixtures("versioning_pg", "ownership_gate_off")
async def test_a_version_saved_meanwhile_is_refused_and_stands(
    presets: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with instance.app.app_context(_MANIFEST):
        store = instance.app.presets.store
        versioned = type(instance.app.versioning.store)
        transaction = versioned.transaction

        @asynccontextmanager
        async def after_another_save(self: Any) -> AsyncIterator[Any]:
            monkeypatch.setattr(versioned, "transaction", transaction)
            await store.save_version("summarise", description="another")
            async with transaction(self) as tx:
                yield tx

        await _create("summarise")
        monkeypatch.setattr(versioned, "transaction", after_another_save)

        with pytest.raises(ConflictError, match="'summarise'"):
            await presets.write_lines("summarise", [_PDF_TO_TEXT])

        assert (await store.get_preset("summarise")).active_version == 2
        active = await store.get_active_body("summarise")
        assert (active.description, active.conversions) == ("another", [])
