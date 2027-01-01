"""The concrete ``PresetStoreView`` over an in-memory generic store.

Pins the view's three jobs: delegation to ``kind="preset"``, generic→preset error
mapping (plus ``PresetNameConflictError``), and the carry-forward/sentinel body
reshaping. The generic store's own Postgres semantics are covered in
``tests/versioning``; here the store is a faithful in-memory stand-in so the view
logic is exercised in isolation.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetBody, PresetSpec
from tai42_contract.presets.errors import (
    PresetActiveVersionMovedError,
    PresetExistsError,
    PresetNameConflictError,
    PresetNotFoundError,
    PresetVersionNotFoundError,
)
from tai42_contract.versioning import ActiveVersion

from tai42_skeleton.presets.store import PresetStoreView, stored_preset_body

from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.preset_ownership import DEPLOYMENT_PRESET


def _spec(name: str = "p", *, base_tool: str = "weather", description: str = "d", fixed_kwargs=None) -> PresetSpec:
    return PresetSpec(name=name, description=description, base_tool=base_tool, fixed_kwargs=fixed_kwargs or {"a": 1})


@pytest.fixture
def store() -> MemoryVersionedStore:
    return MemoryVersionedStore()


@pytest.fixture
def view(store: MemoryVersionedStore) -> PresetStoreView:
    return PresetStoreView(store)


# -- delegation + body round-trip -------------------------------------------


async def test_create_persists_full_body(view, store):
    await view.create_preset(_spec(), extensions=[["chain"]], ownership=DEPLOYMENT_PRESET)
    assert ("preset", "p") in store.docs
    body = await view.get_active_body("p")
    assert body.base_tool == "weather"
    assert body.description == "d"
    assert body.fixed_kwargs == {"a": 1}
    assert body.extensions == [["chain"]]
    # The typed kwargs accessor projects just fixed_kwargs.
    assert await view.get_active_kwargs("p") == {"a": 1}


async def test_description_round_trip_per_version(view):
    # ``description`` is an editable per-version body field: each version body
    # holds the value active when it was saved.
    await view.create_preset(_spec(), extensions=[], ownership=DEPLOYMENT_PRESET)
    await view.save_version("p", description="beta desc")
    assert (await view.get_version("p", 1)).body["description"] == "d"
    assert (await view.get_version("p", 2)).body["description"] == "beta desc"


async def test_list_presets_delegates(view):
    await view.create_preset(_spec("a"), extensions=[], ownership=DEPLOYMENT_PRESET)
    await view.create_preset(_spec("b"), extensions=[], ownership=DEPLOYMENT_PRESET)
    assert sorted(r.name for r in await view.list_presets()) == ["a", "b"]


async def test_the_conversions_round_trip_per_version(view):
    pdf = ConversionLine(from_format="application/pdf", to_format="text/plain")
    await view.create_preset(_spec(), extensions=[], conversions=[pdf], ownership=DEPLOYMENT_PRESET)
    await view.save_version("p", description="new")
    await view.save_version("p", conversions=[])
    stored = [(await view.get_version("p", version)).body["conversions"] for version in (1, 2, 3)]
    assert stored == [[pdf.model_dump()], [pdf.model_dump()], []]


# -- error mapping ----------------------------------------------------------


async def test_duplicate_maps_to_preset_exists(view):
    await view.create_preset(_spec(), extensions=[], ownership=DEPLOYMENT_PRESET)
    with pytest.raises(PresetExistsError):
        await view.create_preset(_spec(), extensions=[], ownership=DEPLOYMENT_PRESET)


async def test_missing_maps_to_preset_not_found(view):
    with pytest.raises(PresetNotFoundError):
        await view.get_preset("nope")
    with pytest.raises(PresetNotFoundError):
        await view.get_active_kwargs("nope")
    with pytest.raises(PresetNotFoundError):
        await view.get_active_body("nope")
    with pytest.raises(PresetNotFoundError):
        await view.list_versions("nope")
    with pytest.raises(PresetNotFoundError):
        await view.save_version("nope", fixed_kwargs={"x": 1})
    with pytest.raises(PresetNotFoundError):
        await view.soft_delete("nope")


async def test_missing_version_maps_to_preset_version_not_found(view):
    await view.create_preset(_spec(), extensions=[], ownership=DEPLOYMENT_PRESET)
    with pytest.raises(PresetVersionNotFoundError):
        await view.get_version("p", 99)
    with pytest.raises(PresetVersionNotFoundError):
        await view.rollback("p", 99)


async def test_rollback_delegates(view):
    await view.create_preset(_spec(fixed_kwargs={"a": 1}), extensions=[], ownership=DEPLOYMENT_PRESET)
    await view.save_version("p", fixed_kwargs={"a": 2})
    rec = await view.rollback("p", 1)
    assert rec.active_version == 1
    assert await view.get_active_kwargs("p") == {"a": 1}


# -- name-conflict guard -----------------------------------------------------


async def test_name_conflict_raises_before_store_write(store):
    async def conflicts(name: str) -> bool:
        return name == "p"

    view = PresetStoreView(store, name_conflicts=conflicts)
    with pytest.raises(PresetNameConflictError):
        await view.create_preset(_spec("p"), extensions=[], ownership=DEPLOYMENT_PRESET)
    # The guard runs before any store write — nothing persisted.
    assert store.docs == {}


async def test_no_conflict_allows_create(store):
    async def conflicts(name: str) -> bool:
        return False

    view = PresetStoreView(store, name_conflicts=conflicts)
    await view.create_preset(_spec("free"), extensions=[], ownership=DEPLOYMENT_PRESET)
    assert ("preset", "free") in store.docs


# -- rename ------------------------------------------------------------------


async def test_rename_preset_delegates(view, store):
    await view.create_preset(_spec("old"), extensions=[], ownership=DEPLOYMENT_PRESET)
    rec = await view.rename_preset("old", "new")
    assert rec.name == "new"
    assert ("preset", "new") in store.docs
    assert ("preset", "old") not in store.docs
    with pytest.raises(PresetNotFoundError):
        await view.get_preset("old")


async def test_rename_absent_maps_to_preset_not_found(view):
    with pytest.raises(PresetNotFoundError):
        await view.rename_preset("nope", "new")


async def test_rename_onto_existing_maps_to_preset_exists(view):
    await view.create_preset(_spec("a"), extensions=[], ownership=DEPLOYMENT_PRESET)
    await view.create_preset(_spec("b"), extensions=[], ownership=DEPLOYMENT_PRESET)
    with pytest.raises(PresetExistsError):
        await view.rename_preset("a", "b")


async def test_rename_name_conflict_raises_before_store_write(store):
    async def conflicts(name: str) -> bool:
        return name == "taken"

    view = PresetStoreView(store, name_conflicts=conflicts)
    await view.create_preset(_spec("src"), extensions=[], ownership=DEPLOYMENT_PRESET)
    with pytest.raises(PresetNameConflictError):
        await view.rename_preset("src", "taken")
    # The predicate gates the NEW name before any store write — the source is intact.
    assert ("preset", "src") in store.docs


async def _rename_before_a_failure(view, store):
    async with store.transaction() as tx:
        await view.rename_preset("old", "new", tx=tx)
        raise RuntimeError("later write failed")


async def test_rename_preset_rolls_back_with_the_caller_s_transaction(view, store):
    await view.create_preset(_spec("old"), extensions=[], ownership=DEPLOYMENT_PRESET)
    with pytest.raises(RuntimeError, match="later write failed"):
        await _rename_before_a_failure(view, store)
    assert [record.name for record in await view.list_presets()] == ["old"]


# -- extensions --------------------------------------------------------------


async def test_create_allows_empty_outer_extensions(view):
    # Empty OUTER list is valid on create (no extensions).
    rec = await view.create_preset(_spec(), extensions=[], ownership=DEPLOYMENT_PRESET)
    assert rec.active_version == 1


# -- carry-forward matrix ----------------------------------------------------


async def _seed(view) -> None:
    await view.create_preset(
        PresetSpec(name="p", description="orig", base_tool="weather", fixed_kwargs={"a": 1}),
        extensions=[["chain"]],
        ownership=DEPLOYMENT_PRESET,
    )


async def test_save_version_omitted_carries_everything(view):
    await _seed(view)
    await view.save_version("p")  # nothing provided
    body = await view.get_active_body("p")
    assert body.base_tool == "weather"
    assert body.description == "orig"
    assert body.fixed_kwargs == {"a": 1}
    assert body.extensions == [["chain"]]


async def test_save_version_overrides_only_provided_fields(view):
    await _seed(view)
    await view.save_version("p", fixed_kwargs={"b": 2})
    body = await view.get_active_body("p")
    # base_tool + description ALWAYS carried; extensions carried (omitted).
    assert body.base_tool == "weather"
    assert body.description == "orig"
    assert body.fixed_kwargs == {"b": 2}
    assert body.extensions == [["chain"]]


async def test_save_version_override_description(view):
    await _seed(view)
    await view.save_version("p", description="new")
    body = await view.get_active_body("p")
    assert body.description == "new"
    assert body.fixed_kwargs == {"a": 1}  # carried
    assert body.extensions == [["chain"]]  # carried


async def test_save_version_override_extensions(view):
    await _seed(view)
    await view.save_version("p", extensions=[["batch"]])
    body = await view.get_active_body("p")
    assert body.extensions == [["batch"]]
    assert body.description == "orig"  # carried
    assert body.fixed_kwargs == {"a": 1}  # carried


async def test_save_version_empty_list_clears_extensions(view):
    await _seed(view)
    await view.save_version("p", extensions=[])
    body = await view.get_active_body("p")
    assert body.extensions == []  # explicitly cleared
    assert body.description == "orig"  # carried, not cleared


async def test_save_version_empty_dict_clears_fixed_kwargs(view):
    await _seed(view)
    await view.save_version("p", fixed_kwargs={})
    body = await view.get_active_body("p")
    assert body.fixed_kwargs == {}  # explicit empty dict is a value, not "not provided"
    assert body.description == "orig"  # never dropped


# -- a save held to the version it was filled from ---------------------------


async def _checked(view: PresetStoreView, name: str) -> ActiveVersion[PresetBody]:
    record = await view.get_preset(name)
    return ActiveVersion(record_id=record.id, version=record.active_version, body=await view.get_active_body(name))


async def test_save_version_fills_the_left_out_fields_from_the_checked_version(view):
    await _seed(view)
    checked = await _checked(view, "p")
    await view.save_version("p", description="new", checked=checked)
    body = await view.get_active_body("p")
    assert (body.description, body.fixed_kwargs, body.extensions) == ("new", {"a": 1}, [["chain"]])


async def test_save_version_is_refused_once_another_save_replaced_the_checked_version(view):
    await _seed(view)
    checked = await _checked(view, "p")
    await view.save_version("p", fixed_kwargs={"b": 2})
    with pytest.raises(PresetActiveVersionMovedError) as exc:
        await view.save_version("p", description="new", checked=checked)
    assert (exc.value.name, exc.value.version) == ("p", 1)
    body = await view.get_active_body("p")
    assert (body.description, body.fixed_kwargs) == ("orig", {"b": 2})
    assert [version.version for version in await view.list_versions("p")] == [1, 2]


async def test_rollback_is_refused_once_another_save_replaced_the_checked_version(view):
    await _seed(view)
    checked = await _checked(view, "p")
    await view.save_version("p", fixed_kwargs={"b": 2})
    with pytest.raises(PresetActiveVersionMovedError) as exc:
        await view.rollback("p", 1, checked=checked)
    assert (exc.value.name, exc.value.version) == ("p", 1)
    assert (await view.get_preset("p")).active_version == 2


async def test_rename_is_refused_once_another_save_replaced_the_checked_version(view):
    await _seed(view)
    checked = await _checked(view, "p")
    await view.save_version("p", fixed_kwargs={"b": 2})
    with pytest.raises(PresetActiveVersionMovedError) as exc:
        await view.rename_preset("p", "q", checked=checked)
    assert (exc.value.name, exc.value.version) == ("p", 1)
    assert (await view.get_preset("p")).active_version == 2
    with pytest.raises(PresetNotFoundError):
        await view.get_preset("q")


async def test_a_save_landing_between_the_fill_and_the_write_is_never_undone(view, store, monkeypatch):
    await _seed(view)
    write = store.save_version

    async def write_after_another_save(*args, **kwargs):
        monkeypatch.setattr(store, "save_version", write)
        await view.save_version("p", fixed_kwargs={"b": 2})
        return await write(*args, **kwargs)

    monkeypatch.setattr(store, "save_version", write_after_another_save)
    with pytest.raises(PresetActiveVersionMovedError):
        await view.save_version("p", description="new")
    body = await view.get_active_body("p")
    assert (body.description, body.fixed_kwargs) == ("orig", {"b": 2})


async def test_save_version_of_a_preset_deleted_since_the_check_is_not_found(view):
    await _seed(view)
    checked = await _checked(view, "p")
    await view.soft_delete("p")
    with pytest.raises(PresetNotFoundError):
        await view.save_version("p", description="new", checked=checked)


# -- description carry-forward + non-empty validation ------------------------


async def test_save_version_description_carries_forward_when_omitted(view):
    await _seed(view)  # created with description "orig"
    await view.save_version("p", fixed_kwargs={"b": 2})
    body = await view.get_active_body("p")
    assert body.description == "orig"  # carried forward on omit


async def test_save_version_explicit_non_empty_description_sets_it(view):
    await _seed(view)
    await view.save_version("p", description="edited")
    assert (await view.get_active_body("p")).description == "edited"


async def test_rollback_restores_older_description(view):
    await view.create_preset(
        PresetSpec(name="p", description="v1 desc", base_tool="weather", fixed_kwargs={"a": 1}),
        extensions=[],
        ownership=DEPLOYMENT_PRESET,
    )
    await view.save_version("p", description="v2 desc")
    assert (await view.get_active_body("p")).description == "v2 desc"
    await view.rollback("p", 1)
    assert (await view.get_active_body("p")).description == "v1 desc"


# -- output_schema carry-forward ---------------------------------------------

_OUTPUT_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"x": {"type": "string"}}}


async def test_create_persists_output_schema(view):
    await view.create_preset(_spec(), extensions=[], output_schema=_OUTPUT_SCHEMA, ownership=DEPLOYMENT_PRESET)
    body = await view.get_active_body("p")
    assert body.output_schema == _OUTPUT_SCHEMA


async def _seed_with_schema(view) -> None:
    await view.create_preset(
        PresetSpec(name="p", description="orig", base_tool="weather", fixed_kwargs={"a": 1}),
        extensions=[["chain"]],
        output_schema=_OUTPUT_SCHEMA,
        ownership=DEPLOYMENT_PRESET,
    )


async def test_save_version_output_schema_carries_forward_when_omitted(view):
    await _seed_with_schema(view)
    # ``output_schema`` omitted → the CARRY_FORWARD sentinel keeps the active value.
    await view.save_version("p", description="new")
    body = await view.get_active_body("p")
    assert body.output_schema == _OUTPUT_SCHEMA
    assert body.description == "new"


async def test_save_version_output_schema_explicit_value_wins(view):
    await _seed_with_schema(view)
    new_schema = {"type": "object", "properties": {"y": {"type": "integer"}}}
    await view.save_version("p", output_schema=new_schema)
    body = await view.get_active_body("p")
    assert body.output_schema == new_schema
    assert body.fixed_kwargs == {"a": 1}  # carried


async def test_save_version_output_schema_explicit_none_clears(view):
    await _seed_with_schema(view)
    # An explicit ``None`` CLEARS the field (distinct from the carry-forward sentinel).
    await view.save_version("p", output_schema=None)
    body = await view.get_active_body("p")
    assert body.output_schema is None
    assert body.fixed_kwargs == {"a": 1}  # carried, not cleared


def test_stored_body_parses_a_described_body():
    raw = {"base_tool": "weather", "description": "d", "fixed_kwargs": {"a": 1}, "extensions": []}
    assert stored_preset_body(raw).description == "d"


def test_stored_body_rejects_a_missing_description():
    with pytest.raises(ValueError, match="description"):
        stored_preset_body({"base_tool": "weather", "fixed_kwargs": {}, "extensions": []})


async def test_a_created_preset_carries_its_ownership_record_on_every_record_read(view) -> None:
    owned = DEPLOYMENT_PRESET.model_copy(update={"owner": "alice"})
    record = await view.create_preset(_spec("p"), extensions=[], ownership=owned)
    assert record.ownership == owned.model_dump(mode="json")
    assert await view.preset_ownership("p") == owned
    assert await view.list_preset_ownership() == [("p", owned)]


async def test_set_preset_ownership_replaces_the_record_and_writes_no_version(view) -> None:
    await view.create_preset(_spec("p"), extensions=[], ownership=DEPLOYMENT_PRESET)
    shared = DEPLOYMENT_PRESET.model_copy(update={"visibility": "shared", "shared_with": "*"})
    await view.set_preset_ownership("p", shared)
    assert await view.preset_ownership("p") == shared
    assert [version.version for version in await view.list_versions("p")] == [1]


async def test_the_ownership_of_an_absent_preset_is_not_found(view) -> None:
    with pytest.raises(PresetNotFoundError):
        await view.preset_ownership("absent")
    with pytest.raises(PresetNotFoundError):
        await view.set_preset_ownership("absent", DEPLOYMENT_PRESET)


async def test_a_stored_preset_with_no_ownership_record_is_refused_loudly(view, store) -> None:
    await store.create("preset", "bare", {"base_tool": "echo", "description": "d"})
    with pytest.raises(ValueError, match="stored preset 'bare' carries no ownership record"):
        await view.preset_ownership("bare")
