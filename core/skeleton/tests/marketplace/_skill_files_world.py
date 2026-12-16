"""A plugin with a ``skill`` item, laid into each layer build as pip installs it, and the stored files it is written to.

:func:`skill_world` wires a :class:`Harness` to the app's content store over a recording provider,
its stored files' records in memory, and the process search path to the harness's plugin layer,
so the installer reads the skill's files off the distribution the fake pip laid there.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import pytest
import yaml
from tai42_contract.app import tai42_app
from tai42_contract.plugins import PluginSpec
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.marketplace.skill_files import installed_skill_version_folder
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.tools import holder_kinds

from .._fakes.gated_stored_files import stage_gated_stored_files
from .._fakes.recording_storage import RecordingStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .._fakes.template_holders import fresh_referees, held_records_shared_with_everyone
from ._installer_fakes import Harness
from ._specs import make_spec, skill_item

SKILL_PACKAGE = "skillpack"
SKILL_FOLDER = "skills/notes"
NOTES_FILES = {"SKILL.md": "# Notes\n", "scripts/helper.py": "print('notes')\n"}
BYTE_CODE_ROW = "scripts/__pycache__/helper.cpython-313.pyc"
INSTALLED_SKILL_RECORD = StoredFileOwnership(owner="deployment", visibility="shared", shared_with="*")


def skill_spec(*, version: str = "1.0.0", provides: list[dict[str, Any]] | None = None) -> PluginSpec:
    """The plugin ``tai42/toolbox`` of package ``skillpack``, providing the skill ``notes`` unless ``provides`` says."""
    return make_spec(package=SKILL_PACKAGE, version=version, provides=provides or [skill_item()])


def version_folder(version: str, item: str = "notes") -> str:
    """The stored-file folder of ``item``'s installed ``version``."""
    return installed_skill_version_folder(item, version)


class SkillWorld:
    """The harness, the content store's provider and the stored files' records a skill test reads."""

    def __init__(self, h: Harness, provider: RecordingStorage, records: MemoryStoredFileOwnership) -> None:
        self.h = h
        self.provider = provider
        self.records = records

    def lay(self, spec: PluginSpec, folders: Mapping[str, Mapping[str, str]] | None = None) -> None:
        """Lay ``spec``'s version of ``skillpack`` into every layer build: its packaged spec and each folder's files.

        ``folders`` maps a folder under the import package to its files' text (default: the skill
        folder with :data:`NOTES_FILES` and the byte-code pip compiles for its script).
        """
        laid = folders if folders is not None else {SKILL_FOLDER: {**NOTES_FILES, BYTE_CODE_ROW: "\x00"}}
        files = {f"{SKILL_PACKAGE}/tai-plugin.yml": yaml.safe_dump(spec.model_dump(mode="json", exclude_none=True))}
        for folder, folder_files in laid.items():
            files.update({f"{SKILL_PACKAGE}/{folder}/{path}": text for path, text in folder_files.items()})
        self.h.pip.layer_files.setdefault(SKILL_PACKAGE, {})[spec.version] = files

    def stored(self, folder: str) -> dict[str, bytes]:
        """The objects the provider holds under ``folder``, by their path under it."""
        prefix = f"{folder}/"
        return {
            key[len(prefix) :]: data for key, (data, _type) in self.provider.objects.items() if key.startswith(prefix)
        }

    def stored_records(self, folder: str) -> dict[str, StoredFileOwnership]:
        """The stored files' records under ``folder``, by their path under it."""
        prefix = f"{folder}/"
        return {key[len(prefix) :]: record for key, record in self.records.records.items() if key.startswith(prefix)}

    def stage_installed(self, version: str, files: Mapping[str, str] | None = None) -> None:
        """Stage ``version``'s folder of ``notes`` as an earlier install wrote it."""
        for path, text in (files or NOTES_FILES).items():
            key = f"{version_folder(version)}/{path}"
            self.provider.put(key, text.encode("utf-8"))
            self.records.records[key] = INSTALLED_SKILL_RECORD

    def hold(self, monkeypatch: pytest.MonkeyPatch, resource_id: str) -> str:
        """Make a hook ``h`` name ``resource_id``; answer the head of the store's held refusal of its delete."""
        holder = holder_kinds.HOOK.holder(
            name="h", locator={"template": resource_id, "site": "condition"}, summary=f"hook 'h' names {resource_id!r}"
        )

        async def referee(ids: frozenset[str]) -> list[ReferenceHolder]:
            return [holder] if resource_id in ids else []

        held_records_shared_with_everyone(monkeypatch)
        fresh_referees(monkeypatch).register(referee)
        return f"file {resource_id} cannot be deleted"


@contextmanager
def skill_world(monkeypatch: pytest.MonkeyPatch, **harness_kwargs: Any) -> Iterator[SkillWorld]:
    """A :class:`SkillWorld` whose app, bound to ``tai42_app``, serves the content store for the block."""
    monkeypatch.setattr("importlib.metadata.version", lambda name: "0.1.0")
    h = Harness(**harness_kwargs)
    monkeypatch.setattr(
        "tai42_skeleton.marketplace.environments.current_builds.configured_plugins_dir", lambda: h.plugins_dir
    )
    records = stage_gated_stored_files(monkeypatch)
    provider = instance.app.storage.provider
    assert isinstance(provider, RecordingStorage)
    with tai42_app.bound(instance.app):
        yield SkillWorld(h, provider, records)
