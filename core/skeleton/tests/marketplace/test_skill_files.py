"""The installed skills' stored folders, and the installed distribution their files are read off."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from pathlib import Path

import pytest
from tests.db._hook_editable import DIST as HOOK_DIST
from tests.db._hook_editable import lay_out as lay_out_hook_editable
from tests.db._hook_editable import spec_yaml as hook_editable_spec

from tai42_skeleton.marketplace import skill_files
from tai42_skeleton.marketplace.errors import MarketplaceError
from tai42_skeleton.marketplace.skill_files import (
    WrittenSkillFolders,
    installed_skill_item_folder,
    installed_skill_version_folder,
    write_skill_folders,
)
from tai42_skeleton.storage.ownership import StoredFileRecordHomeRefusalError

from .._fakes.stored_file_ownership import HomeRefusedClaimLandings, install_stored_file_ownership
from ._skill_files_world import skill_spec, skill_world, version_folder
from ._specs import make_spec, skill_item


def test_an_installed_skill_s_version_folder_sits_under_its_item_folder_in_the_installed_skills_place() -> None:
    assert installed_skill_item_folder("notes") == ".tai42-skills/notes"
    assert installed_skill_version_folder("notes", "1.2.0") == ".tai42-skills/notes/1.2.0"


def _not_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    return "acme-absent-skillpack"


def _hook_served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    install = lay_out_hook_editable(tmp_path, "editables", spec_text=hook_editable_spec())
    monkeypatch.syspath_prepend(str(install.site))
    return HOOK_DIST


def _packaging_no_spec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    return "tai42-skeleton"


def _recording_no_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    (tmp_path / "site" / "stray-1.0.0.dist-info").mkdir(parents=True)
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    return "stray"


@pytest.mark.parametrize(
    ("installed", "cause"),
    [
        (_not_installed, r"^distribution 'acme-absent-skillpack' is not installed"),
        (_hook_served, rf"^distribution '{HOOK_DIST}' is an editable install served by an import hook"),
        (_packaging_no_spec, r"^distribution 'tai42-skeleton' packages no tai-plugin\.yml"),
        (_recording_no_name, r"stray-1\.0\.0\.dist-info records no Name"),
    ],
    ids=["not-installed", "hook-served-editable", "packaging-no-spec", "metadata-unreadable"],
)
async def test_a_skill_write_whose_distribution_cannot_be_read_names_why(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    installed: Callable[[pytest.MonkeyPatch, Path], str],
    cause: str,
) -> None:
    monkeypatch.setattr("tai42_skeleton.marketplace.environments.current_builds.configured_plugins_dir", lambda: None)
    spec = make_spec(package=installed(monkeypatch, tmp_path), provides=[skill_item()])

    with pytest.raises(MarketplaceError, match=cause):
        await write_skill_folders(spec, WrittenSkillFolders())


async def test_an_installed_file_whose_record_the_home_refuses_leaves_nothing_though_a_hook_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = skill_spec()
    files = [("SKILL.md", b"# Notes")]
    monkeypatch.setattr(
        skill_files, "_installed_item_files", lambda _package, items: [(item, files) for item, _skill in items]
    )
    with skill_world(monkeypatch) as world:
        world.hold(monkeypatch, f"{version_folder(spec.version)}/SKILL.md")
        install_stored_file_ownership(monkeypatch, HomeRefusedClaimLandings())

        with pytest.raises(StoredFileRecordHomeRefusalError):
            await write_skill_folders(spec, WrittenSkillFolders())

        assert world.stored(version_folder(spec.version)) == {}
