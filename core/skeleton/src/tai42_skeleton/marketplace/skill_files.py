"""The installed skills' files: the place of the store the marketplace's install, update and uninstall write.

A ``skill`` item's files are the files its installed distribution's ``RECORD`` lists under
``<top-level package>/<path>/``, less the byte-code under a ``__pycache__`` directory. Each is
written as the stored file ``.tai42-skills/<item>/<version>/<its path under the folder>``, owned by
the deployment and shared with ``*``, through the store's own acts on stored files: no door's key
check, under the store's records and its hold.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.ownership import EVERYONE
from tai42_contract.plugins import PluginItem, PluginItemKind, PluginSpec
from tai42_contract.storage import directory_prefix
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.marketplace.environments.current_builds import installed_distribution
from tai42_skeleton.marketplace.errors import PluginsDirError, SkillPathEmptyError
from tai42_skeleton.marketplace.installed_packages import read_distribution
from tai42_skeleton.marketplace.installed_specs import distribution_spec
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_file_ownership
from tai42_skeleton.storage.stored_files import delete_stored_files, put_stored_file

INSTALLED_SKILLS_DIR_ID: Final = ".tai42-skills"

_BYTE_CODE_DIR: Final = "__pycache__"

_INSTALLED_SKILL_FILE: Final = StoredFileOwnership(
    owner=DEPLOYMENT_PRINCIPAL, visibility="shared", shared_with=EVERYONE
)


@dataclass
class WrittenSkillFolders:
    """The version folders a skill write created, filled as it goes: the folders its unwind removes.

    A version's folder the write found already there is not listed: it is written again and kept.
    """

    created: list[str] = field(default_factory=list[str])


def installed_skill_item_folder(item: str) -> str:
    """The stored folder holding every installed version's folder of the skill item ``item``."""
    return f"{INSTALLED_SKILLS_DIR_ID}/{item}"


def installed_skill_version_folder(item: str, version: str) -> str:
    """The stored folder holding the files of the skill item ``item`` as its ``version`` installed them."""
    return f"{installed_skill_item_folder(item)}/{version}"


def skill_names(spec: PluginSpec) -> list[str]:
    """The names of ``spec``'s ``skill`` items, in the spec's order."""
    return [item.name for item in _skill_items(spec)]


def require_skill_store(spec: PluginSpec) -> None:
    """Refuse a ``spec`` with a ``skill`` item where the deployment keeps no stored files, with the store's ``501``.

    No storage provider is ``storage needs a storage-provider plugin``; no records' home is the
    stored file store's not-configured text. A spec with no ``skill`` item reads nothing.
    """
    if not _skill_items(spec):
        return
    require_storage_provider()
    stored_file_ownership()


async def write_skill_folders(spec: PluginSpec, written: WrittenSkillFolders) -> None:
    """Write each ``skill`` item's files of ``spec``'s installed distribution as its version's folder.

    Every item's files are read first: an item whose folder holds no file in the installed
    package raises :class:`SkillPathEmptyError`, nothing written. Each version folder no record
    stood under is added to ``written`` before its first file is written, so a write that fails
    part way leaves ``written`` naming what it created.
    """
    items = _skill_items(spec)
    if not items:
        return
    to_write = _installed_item_files(spec, items)
    for item, files in to_write:
        folder = installed_skill_version_folder(item.name, spec.version)
        if not await _stored_files_under(folder):
            written.created.append(folder)
        for relative, data in files:
            await _put_installed_file(f"{folder}/{relative}", data)


async def delete_skill_items(names: Collection[str]) -> None:
    """Delete every installed version's folder of the skill items ``names``, all or none, under the store's hold.

    The files are the store's records under ``.tai42-skills/<item>/``; none read deletes nothing. A
    record naming one of them refuses the whole delete with the store's held text, nothing deleted.
    """
    await _delete_folders(installed_skill_item_folder(name) for name in names)


async def remove_created_folders(written: WrittenSkillFolders) -> None:
    """Delete the version folders ``written`` names as created, as :func:`delete_skill_items` deletes."""
    await _delete_folders(written.created)


def _skill_items(spec: PluginSpec) -> list[PluginItem]:
    return [item for item in spec.provides if item.kind is PluginItemKind.SKILL]


def _installed_item_files(
    spec: PluginSpec, items: list[PluginItem]
) -> list[tuple[PluginItem, list[tuple[str, bytes]]]]:
    """Each of ``items`` with its files' paths under its folder and their bytes, read off the installed distribution.

    The folder is ``<top_level>/<path>/`` of the distribution's ``RECORD``, ``<top_level>`` the
    import package holding the packaged spec. An item with no file there raises
    :class:`SkillPathEmptyError`.
    """
    package = spec.package
    dist = None if package is None else installed_distribution(package)
    if dist is None:
        raise PluginsDirError(
            f"distribution {package!r} is not installed in the current environment; its skill items' files "
            "cannot be read"
        )
    read = read_distribution(dist)
    located = distribution_spec(read)
    if not isinstance(located, tuple):
        raise PluginsDirError(
            f"distribution {package!r} records no packaged {PLUGIN_SPEC_FILENAME}; its skill items' files cannot "
            "be read"
        )
    top_level = located[1].name
    found: list[tuple[PluginItem, list[tuple[str, bytes]]]] = []
    for item in items:
        assert item.skill is not None  # noqa: S101 a skill item carries its block
        folder = (top_level, *item.skill.path.split("/"))
        files = [
            ("/".join(row.parts[len(folder) :]), Path(str(dist.locate_file(row))).read_bytes())
            for row in read.recorded
            if row.parts[: len(folder)] == folder
            and len(row.parts) > len(folder)
            and _BYTE_CODE_DIR not in row.parts[len(folder) : -1]
        ]
        if not files:
            raise SkillPathEmptyError(
                f"plugin item {item.name}: skill path {item.skill.path} holds no file in the installed package"
            )
        found.append((item, files))
    return found


async def _put_installed_file(resource_id: str, data: bytes) -> None:
    manager = tai42_app.storage.resource_manager

    async def write_object() -> None:
        await manager.upload_bytes(resource_id, data)

    async def remove_object() -> None:
        await manager.delete_object(resource_id, standing=nullcontext())

    await put_stored_file(resource_id, _INSTALLED_SKILL_FILE, write_object, remove_object)


async def _stored_files_under(folder: str) -> list[tuple[str, StoredFileOwnership]]:
    return await stored_file_ownership().read_under(directory_prefix(folder))


async def _delete_folders(folders: Iterable[str]) -> None:
    files = [row for folder in folders for row in await _stored_files_under(folder)]
    if not files:
        return
    manager = tai42_app.storage.resource_manager
    resource_ids = [resource_id for resource_id, _ in files]

    async def delete_objects(standing: AbstractAsyncContextManager[None]) -> None:
        await manager.delete_objects(resource_ids, standing=standing)

    await delete_stored_files(files, delete_objects)
