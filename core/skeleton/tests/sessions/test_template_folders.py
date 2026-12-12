"""A template's stored folders: its skills, then each folder its kind's schema found in ``kind_settings``."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.sessions.template_folders import kind_settings_folders, template_folders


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
    found = template_folders(body, kind_settings_folders(_Settings, kind_settings))
    return [(each.label, each.field, each.place) for each in found]


def test_the_skills_come_first_then_each_folder_at_its_place_as_the_body_named_it() -> None:
    settings = {
        "reference-docs": {"name": "d", "source": "docs"},
        "shelves": {"top": {"folders": [{"name": "a", "source": "a"}, {"name": "b", "source": "b"}]}},
    }
    assert _found(settings) == [
        ("skill guide", "skills", None),
        ("kind_settings.reference-docs", "kind_settings", ("reference-docs",)),
        ("kind_settings.shelves.top.folders[0]", "kind_settings", ("shelves", "top", "folders", 0)),
        ("kind_settings.shelves.top.folders[1]", "kind_settings", ("shelves", "top", "folders", 1)),
    ]


def test_a_member_the_body_named_by_its_field_name_is_found_under_that_name() -> None:
    assert _found({"docs": {"name": "d", "source": "docs"}})[1:] == [("kind_settings.docs", "kind_settings", ("docs",))]


def test_a_schema_s_default_folder_is_no_folder_the_body_named() -> None:
    assert _found({}) == [("skill guide", "skills", None)]
