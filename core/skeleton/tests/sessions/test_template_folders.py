"""A template's stored folders: its skills, then each folder in what its kind's schema validated."""

from __future__ import annotations

from typing import Annotated, Any

import pytest
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, RootModel
from pydantic.dataclasses import dataclass
from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.sessions.template_folders import SettingsPlace, kind_settings_folders, template_folders


class _Shelf(BaseModel):
    folders: list[StoredFolder] = Field(default_factory=list[StoredFolder])


class _Settings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    docs: StoredFolder | None = Field(default=None, alias="reference-docs")
    shelves: dict[str, _Shelf] = Field(default_factory=dict[str, _Shelf])
    fallback: StoredFolder = StoredFolder(name="default", source="defaults")


def _found(kind_settings: dict[str, Any]) -> list[tuple[str, str, Any]]:
    body = AgentTemplateBody(
        kind="neutral",
        instructions="",
        skills=[StoredFolder(name="guide", source="guides")],
        kind_settings=kind_settings,
    )
    _, settings_folders = kind_settings_folders(_Settings, kind_settings)
    return [(each.label, each.field, each.place) for each in template_folders(body, settings_folders)]


def test_the_skills_come_first_then_each_folder_at_its_place_in_the_schema_s_dump() -> None:
    settings = {
        "reference-docs": {"name": "d", "source": "docs"},
        "shelves": {"top": {"folders": [{"name": "a", "source": "a"}, {"name": "b", "source": "b"}]}},
    }
    assert _found(settings) == [
        ("skill guide", "skills", None),
        ("kind_settings.reference-docs", "kind_settings", ("reference-docs",)),
        ("kind_settings.shelves.top.folders[0]", "kind_settings", ("shelves", "top", "folders", 0)),
        ("kind_settings.shelves.top.folders[1]", "kind_settings", ("shelves", "top", "folders", 1)),
        ("kind_settings.fallback", "kind_settings", ("fallback",)),
    ]


def test_a_member_the_body_named_by_its_field_name_is_found_under_the_schema_s_serialization_key() -> None:
    assert _found({"docs": {"name": "d", "source": "docs"}})[1:2] == [
        ("kind_settings.reference-docs", "kind_settings", ("reference-docs",))
    ]


def test_a_schema_s_default_folder_is_found_in_what_the_schema_validated() -> None:
    assert _found({}) == [("skill guide", "skills", None), ("kind_settings.fallback", "kind_settings", ("fallback",))]


def test_the_settings_are_the_schema_s_dump_by_its_serialization_keys() -> None:
    settings, _ = kind_settings_folders(_Settings, {"docs": {"name": "d", "source": "docs"}})
    assert settings == {
        "reference-docs": {"name": "d", "source": "docs", "files": None},
        "shelves": {},
        "fallback": {"name": "default", "source": "defaults", "files": None},
    }


class _Nested(BaseModel):
    f: StoredFolder
    g: int


class _NotAFolder(BaseModel):
    name: str
    source: str


def _copied(value: object) -> object:
    return dict(value) if isinstance(value, dict) else value


def _from_text(value: object) -> object:
    if isinstance(value, str):
        name, source = value.split(":")
        return {"name": name, "source": source}
    return value


@dataclass
class _Held:
    folder: StoredFolder = Field(alias="the-folder")


class _Shapes(BaseModel):
    discarded: _Nested | dict[str, Any] | None = None
    kept: _NotAFolder | StoredFolder | None = None
    copied: Annotated[StoredFolder | None, BeforeValidator(_copied)] = None
    texted: Annotated[StoredFolder | None, BeforeValidator(_from_text)] = None
    by_slot: dict[int, StoredFolder] = Field(default_factory=dict[int, StoredFolder])
    held: _Held | None = None
    pair: tuple[int, StoredFolder] | None = None
    bag: frozenset[StoredFolder] = frozenset()
    anything: Any = None


def _places(schema: type[BaseModel], kind_settings: dict[str, Any]) -> list[SettingsPlace | None]:
    settings, found = kind_settings_folders(schema, kind_settings)
    for each in found:
        assert each.place is not None
        node: Any = settings
        for step in each.place:
            node = node[step]
        assert (node["name"], node["source"]) == (each.folder.name, each.folder.source)
    return [each.place for each in found]


_FOLDER = {"name": "n", "source": "s"}


@pytest.mark.parametrize(
    ("kind_settings", "places"),
    [
        ({"discarded": {"f": _FOLDER, "g": "word"}}, []),
        ({"kept": _FOLDER}, []),
        ({"kept": {**_FOLDER, "files": None}}, [("kept",)]),
        ({"copied": _FOLDER}, [("copied",)]),
        ({"texted": "n:s"}, [("texted",)]),
        ({"by_slot": {"1": _FOLDER}}, [("by_slot", "1")]),
        ({"held": {"the-folder": _FOLDER}}, [("held", "the-folder")]),
        ({"pair": [1, _FOLDER]}, [("pair", 1)]),
        ({"bag": [_FOLDER, {"name": "m", "source": "t"}]}, [("bag", 0), ("bag", 1)]),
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
    kind_settings: dict[str, Any], places: list[SettingsPlace]
) -> None:
    assert _places(_Shapes, kind_settings) == places


class _RootFolder(RootModel[StoredFolder]):
    pass


class _SubFolder(StoredFolder):
    pass


@pytest.mark.parametrize("schema", [_RootFolder, _SubFolder], ids=["root-model", "subclass"])
def test_a_schema_whose_root_is_a_folder_finds_it_at_kind_settings(schema: type[BaseModel]) -> None:
    settings, found = kind_settings_folders(schema, _FOLDER)
    assert settings == {**_FOLDER, "files": None}
    assert [(each.label, each.place) for each in found] == [("kind_settings", ())]
