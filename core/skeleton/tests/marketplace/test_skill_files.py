"""The installed skills' stored folders: one item's folder of versions, and one version's folder under it."""

from __future__ import annotations

from tai42_skeleton.marketplace.skill_files import installed_skill_item_folder, installed_skill_version_folder


def test_an_installed_skill_s_version_folder_sits_under_its_item_folder_in_the_installed_skills_place() -> None:
    assert installed_skill_item_folder("notes") == ".tai42-skills/notes"
    assert installed_skill_version_folder("notes", "1.2.0") == ".tai42-skills/notes/1.2.0"
