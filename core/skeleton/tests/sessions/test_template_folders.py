"""A template's stored folders: its skills, then its kind folders, each with its refusals' label and its field."""

from __future__ import annotations

from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.sessions.template_folders import TemplateFolder, template_folders


def test_a_template_s_folders_are_its_skills_then_its_kind_folders_each_in_its_order() -> None:
    skills = [StoredFolder(name="b", source="guides"), StoredFolder(name="a", source="notes")]
    kind_folders = [StoredFolder(name="b", source="notes"), StoredFolder(name="c", source="docs")]
    body = AgentTemplateBody(kind="neutral", instructions="", skills=skills, kind_folders=kind_folders)

    assert template_folders(body) == [
        TemplateFolder(noun="skill", field="skills", folder=skills[0]),
        TemplateFolder(noun="skill", field="skills", folder=skills[1]),
        TemplateFolder(noun="kind folder", field="kind_folders", folder=kind_folders[0]),
        TemplateFolder(noun="kind folder", field="kind_folders", folder=kind_folders[1]),
    ]
    assert [each.label for each in template_folders(body)] == ["skill b", "skill a", "kind folder b", "kind folder c"]


def test_a_template_with_no_folders_has_none() -> None:
    assert template_folders(AgentTemplateBody(kind="neutral", instructions="")) == []
