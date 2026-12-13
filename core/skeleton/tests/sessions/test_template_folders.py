"""A template's stored folders: its skills, then each folder in what its kind's schema validated."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, TypedDict

import pytest
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_serializer, model_serializer
from pydantic_core.core_schema import SerializerFunctionWrapHandler
from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.sessions.template_folders import (
    TemplateFolder,
    UnmirroredDumpError,
    kind_settings_folders,
    template_folders,
)

from ._folder_shapes import (
    ComputedFolder,
    Held,
    Nested,
    Role,
    RootFolder,
    Stamp,
    SubFolder,
    copied_dict,
    folder_from_text,
)

#: A path into the stored ``kind_settings``, as a test expects a folder's mapping there.
type _Path = tuple[str | int, ...]


class _Shelf(BaseModel):
    folders: list[StoredFolder] = Field(default_factory=list[StoredFolder])


class _Settings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    docs: StoredFolder | None = Field(default=None, alias="reference-docs")
    shelves: dict[str, _Shelf] = Field(default_factory=dict[str, _Shelf])
    fallback: StoredFolder = StoredFolder(name="default", source="defaults")


def _node(settings: dict[str, Any], path: _Path) -> Any:
    node: Any = settings
    for step in path:
        node = node[step]
    return node


def _assert_found(
    settings: dict[str, Any], found: list[TemplateFolder], expected: list[tuple[str, str, _Path | None]]
) -> None:
    """Each folder has the expected label and field, and ``stored`` is its own mapping at the path in ``settings``."""
    assert [(each.label, each.field) for each in found] == [(label, field) for label, field, _ in expected]
    for each, (_, _, path) in zip(found, expected, strict=True):
        if path is None:
            assert each.stored is None
        else:
            assert each.stored is _node(settings, path)


def _check_found(kind_settings: dict[str, Any], expected: list[tuple[str, str, _Path | None]]) -> None:
    body = AgentTemplateBody(
        kind="neutral",
        instructions="",
        skills=[StoredFolder(name="guide", source="guides")],
        kind_settings=kind_settings,
    )
    settings, settings_folders = kind_settings_folders(_Settings, kind_settings)
    _assert_found(settings, template_folders(body, settings_folders), expected)


def test_the_skills_come_first_then_each_folder_at_its_place_in_the_schema_s_dump() -> None:
    settings = {
        "reference-docs": {"name": "d", "source": "docs"},
        "shelves": {"top": {"folders": [{"name": "a", "source": "a"}, {"name": "b", "source": "b"}]}},
    }
    _check_found(
        settings,
        [
            ("skill guide", "skills", None),
            ("kind_settings.reference-docs", "kind_settings", ("reference-docs",)),
            ("kind_settings.shelves.top.folders[0]", "kind_settings", ("shelves", "top", "folders", 0)),
            ("kind_settings.shelves.top.folders[1]", "kind_settings", ("shelves", "top", "folders", 1)),
            ("kind_settings.fallback", "kind_settings", ("fallback",)),
        ],
    )


def test_a_member_the_body_named_by_its_field_name_is_found_under_the_schema_s_serialization_key() -> None:
    _check_found(
        {"docs": {"name": "d", "source": "docs"}},
        [
            ("skill guide", "skills", None),
            ("kind_settings.reference-docs", "kind_settings", ("reference-docs",)),
            ("kind_settings.fallback", "kind_settings", ("fallback",)),
        ],
    )


def test_a_schema_s_default_folder_is_found_in_what_the_schema_validated() -> None:
    _check_found({}, [("skill guide", "skills", None), ("kind_settings.fallback", "kind_settings", ("fallback",))])


def test_the_settings_are_the_schema_s_dump_by_its_serialization_keys() -> None:
    settings, _ = kind_settings_folders(_Settings, {"docs": {"name": "d", "source": "docs"}})
    assert settings == {
        "reference-docs": {"name": "d", "source": "docs", "files": None},
        "shelves": {},
        "fallback": {"name": "default", "source": "defaults", "files": None},
    }


class _NotAFolder(BaseModel):
    name: str
    source: str


class _Shapes(BaseModel):
    discarded: Nested | dict[str, Any] | None = None
    kept: _NotAFolder | StoredFolder | None = None
    copied: Annotated[StoredFolder | None, BeforeValidator(copied_dict)] = None
    texted: Annotated[StoredFolder | None, BeforeValidator(folder_from_text)] = None
    by_slot: dict[int, StoredFolder] = Field(default_factory=dict[int, StoredFolder])
    held: Held | None = None
    pair: tuple[int, StoredFolder] | None = None
    bag: frozenset[StoredFolder] = frozenset()
    anything: Any = None


_FOLDER = {"name": "n", "source": "s"}


@pytest.mark.parametrize(
    ("kind_settings", "places"),
    [
        ({"discarded": {"f": _FOLDER, "g": "word"}}, []),
        ({"kept": _FOLDER}, []),
        ({"kept": {**_FOLDER, "files": None}}, [("kind_settings.kept", ("kept",))]),
        ({"copied": _FOLDER}, [("kind_settings.copied", ("copied",))]),
        ({"texted": "n:s"}, [("kind_settings.texted", ("texted",))]),
        ({"by_slot": {"1": _FOLDER}}, [("kind_settings.by_slot.1", ("by_slot", "1"))]),
        ({"held": {"the-folder": _FOLDER}}, [("kind_settings.held.the-folder", ("held", "the-folder"))]),
        ({"pair": [1, _FOLDER]}, [("kind_settings.pair[1]", ("pair", 1))]),
        (
            {"bag": [_FOLDER, {"name": "m", "source": "t"}]},
            [("kind_settings.bag[0]", ("bag", 0)), ("kind_settings.bag[1]", ("bag", 1))],
        ),
        ({"anything": _FOLDER}, []),
    ],
    ids=[
        "discarded-union-branch",
        "union-keeps-another-model",
        "union-keeps-the-folder",
        "validator-copy",
        "validator-from-text",
        "coerced-key",
        "dataclass-alias",
        "tuple",
        "set",
        "any",
    ],
)
def test_each_folder_the_schema_validated_is_found_at_its_place_in_the_dump(
    kind_settings: dict[str, Any], places: list[tuple[str, _Path]]
) -> None:
    settings, found = kind_settings_folders(_Shapes, kind_settings)
    _assert_found(settings, found, [(label, "kind_settings", path) for label, path in places])


@pytest.mark.parametrize("schema", [RootFolder, SubFolder], ids=["root-model", "subclass"])
def test_a_schema_whose_root_is_a_folder_finds_it_at_kind_settings(schema: type[BaseModel]) -> None:
    settings, found = kind_settings_folders(schema, _FOLDER)
    assert settings == {**_FOLDER, "files": None}
    _assert_found(settings, found, [("kind_settings", "kind_settings", ())])


class _Color(StrEnum):
    RED = "red"


class _ByRole(BaseModel):
    by: dict[Role, StoredFolder]


class _ByColor(BaseModel):
    by: dict[_Color, StoredFolder]


class _ByFlag(BaseModel):
    by: dict[bool, StoredFolder]


class _ByTime(BaseModel):
    by: dict[datetime, StoredFolder]


class _BySlot(BaseModel):
    by: dict[int, StoredFolder]


@pytest.mark.parametrize(
    ("schema", "key", "dumped_key"),
    [
        (_ByRole, "lead", "lead"),
        (_ByColor, "red", "red"),
        (_ByFlag, "true", "true"),
        (_ByTime, "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        (_BySlot, "1", "1"),
    ],
    ids=["enum", "str-enum", "bool", "datetime", "int"],
)
def test_a_folder_under_a_mapping_is_found_under_the_key_the_dump_writes(
    schema: type[BaseModel], key: str, dumped_key: str
) -> None:
    settings, found = kind_settings_folders(schema, {"by": {key: _FOLDER}})
    _assert_found(settings, found, [(f"kind_settings.by.{dumped_key}", "kind_settings", ("by", dumped_key))])


class _WrappedFolder(BaseModel):
    docs: StoredFolder

    @field_serializer("docs")
    def _wrapped(self, docs: StoredFolder) -> dict[str, Any]:
        return {"wrapped": docs.model_dump(mode="json")}


class _DroppedMember(BaseModel):
    docs: StoredFolder

    @model_serializer(mode="wrap")
    def _dropped(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        dumped = handler(self)
        del dumped["docs"]
        return dumped


class _TextedShelf(BaseModel):
    shelf: list[StoredFolder]

    @field_serializer("shelf")
    def _texted(self, shelf: list[StoredFolder]) -> str:
        return ",".join(folder.name for folder in shelf)


class _MixedKeys(BaseModel):
    by: dict[int | str, StoredFolder]


class _ExcludedFolder(BaseModel):
    docs: StoredFolder
    hidden: StoredFolder = Field(exclude=True)


class _ExcludedIfFolder(BaseModel):
    docs: StoredFolder
    hidden: StoredFolder = Field(exclude_if=lambda _: True)


class _TextedRoot(BaseModel):
    note: str

    @model_serializer
    def _texted(self) -> str:
        return self.note


@pytest.mark.parametrize(
    ("schema", "kind_settings", "text"),
    [
        (_WrappedFolder, {"docs": _FOLDER}, "at kind_settings.docs: no folder n from s there"),
        (_DroppedMember, {"docs": _FOLDER}, "at kind_settings: no member docs"),
        (
            _TextedShelf,
            {"shelf": [_FOLDER, {"name": "m", "source": "t"}]},
            "at kind_settings.shelf: 2 members validated, str dumped",
        ),
        (_MixedKeys, {"by": {"1": _FOLDER, 1: _FOLDER}}, "at kind_settings.by: 2 members validated, 1 dumped"),
        (_ExcludedFolder, {"docs": _FOLDER, "hidden": _FOLDER}, "at kind_settings: no member hidden"),
        (_ExcludedIfFolder, {"docs": _FOLDER, "hidden": _FOLDER}, "at kind_settings: no member hidden"),
        (_TextedRoot, {"note": "n"}, "at kind_settings: no mapping there"),
    ],
    ids=[
        "wrapped-folder",
        "dropped-member",
        "list-as-text",
        "two-keys-one-json-key",
        "excluded-folder",
        "excluded-if-folder",
        "root-as-text",
    ],
)
def test_a_dump_that_does_not_mirror_what_the_schema_validated_raises_at_the_place(
    schema: type[BaseModel], kind_settings: dict[Any, Any], text: str
) -> None:
    with pytest.raises(UnmirroredDumpError) as raised:
        kind_settings_folders(schema, kind_settings)
    assert str(raised.value) == f"its schema's dump does not mirror what it validated {text}"


class _StampedBeside(BaseModel):
    docs: StoredFolder
    when: Stamp


class _TaggedBeside(BaseModel):
    docs: StoredFolder
    tags: list[str]

    @field_serializer("tags")
    def _texted(self, tags: list[str]) -> str:
        return ",".join(tags)


class _CountedBeside(BaseModel):
    docs: StoredFolder
    by: dict[int | str, int]


class _NotedBeside(BaseModel):
    docs: StoredFolder
    note: str | None = Field(default=None, exclude_if=lambda note: note is None)


class _OptionalFolder(BaseModel):
    docs: StoredFolder | None = Field(default=None, exclude_if=lambda docs: docs is None)


class _Pair(TypedDict):
    a: int
    b: Annotated[int, Field(exclude=True)]


class _PairBeside(BaseModel):
    docs: StoredFolder
    pair: _Pair


class _StampOnly(BaseModel):
    when: Stamp


_STORED_FOLDER = {**_FOLDER, "files": None}


@pytest.mark.parametrize(
    ("schema", "kind_settings", "stored", "places"),
    [
        (
            _StampedBeside,
            {"docs": _FOLDER, "when": {"year": 2026, "month": 1}},
            {"docs": _STORED_FOLDER, "when": "2026-01"},
            [("kind_settings.docs", ("docs",))],
        ),
        (
            _TaggedBeside,
            {"docs": _FOLDER, "tags": ["a", "b"]},
            {"docs": _STORED_FOLDER, "tags": "a,b"},
            [("kind_settings.docs", ("docs",))],
        ),
        (
            _CountedBeside,
            {"docs": _FOLDER, "by": {"1": 1, 1: 2}},
            {"docs": _STORED_FOLDER, "by": {"1": 2}},
            [("kind_settings.docs", ("docs",))],
        ),
        (_NotedBeside, {"docs": _FOLDER}, {"docs": _STORED_FOLDER}, [("kind_settings.docs", ("docs",))]),
        (_OptionalFolder, {}, {}, []),
        (
            _PairBeside,
            {"docs": _FOLDER, "pair": {"a": 1, "b": 2}},
            {"docs": _STORED_FOLDER, "pair": {"a": 1}},
            [("kind_settings.docs", ("docs",))],
        ),
        (_StampOnly, {"when": {"year": 2026, "month": 1}}, {"when": "2026-01"}, []),
        (
            ComputedFolder,
            {"source": "s"},
            {"source": "s", "reference-docs": {"name": "c", "source": "s", "files": None}},
            [("kind_settings.reference-docs", ("reference-docs",))],
        ),
    ],
    ids=[
        "member-serialized-as-text",
        "list-serialized-as-text",
        "two-keys-one-json-key",
        "excluded-if-member",
        "excluded-if-folder-left-unset",
        "typed-dict-excluded-key",
        "no-folder-member-serialized-as-text",
        "computed-folder",
    ],
)
def test_a_dump_reshaped_where_no_folder_is_stored_as_written_with_each_folder_at_its_place(
    schema: type[BaseModel], kind_settings: dict[Any, Any], stored: dict[str, Any], places: list[tuple[str, _Path]]
) -> None:
    settings, found = kind_settings_folders(schema, kind_settings)
    assert settings == stored
    _assert_found(settings, found, [(label, "kind_settings", path) for label, path in places])
