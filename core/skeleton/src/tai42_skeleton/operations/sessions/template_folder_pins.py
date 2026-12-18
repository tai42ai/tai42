"""The save's pin of a template's stored folders: each folder's files, listed once among those the saver may read.

A folder is the stored files whose id begins with ``<source>/``; the save lists that prefix and
keeps the ids the acting principal reads, so a version's files are fixed at its save. A person's
folder names its ``source``, and a source that is no store key has no stored file under it. An
installed skill's folder is named by its ``item``: the save resolves its ``version`` and its
``source`` from the manifest's entry, then pins its files as a person's folder's.
"""

from __future__ import annotations

from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.marketplace.installed_skills import installed_skill
from tai42_skeleton.marketplace.skill_files import installed_skill_version_folder
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import records_in_reach
from tai42_skeleton.sessions.template_folders import STORED_FOLDER_FIELDS, TemplateFolder, template_folders
from tai42_skeleton.storage.ownership import FILE_FEATURE, stored_file_ownership
from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path


def _no_file_refusal(placed: TemplateFolder, source: object) -> BadRequestError:
    return BadRequestError(f"{placed.label}: no stored file under {source}", extra={"field": placed.field})


def _resolved(placed: TemplateFolder) -> StoredFolder:
    """``placed``'s folder with an installed skill's ``version`` and ``source`` resolved; a person's as it is."""
    folder = placed.folder
    if folder.item is None:
        try:
            safe_template_path(folder.source)
        except UnsafeTemplatePathError:
            raise _no_file_refusal(placed, folder.source) from None
        return folder
    entry = installed_skill(folder.item)
    if entry is None:
        raise BadRequestError(f"{placed.label}: skill {folder.item} is not installed", extra={"field": placed.field})
    return folder.model_copy(
        update={"version": entry.version, "source": installed_skill_version_folder(folder.item, entry.version)}
    )


async def _pinned(placed: TemplateFolder) -> StoredFolder:
    """``placed``'s folder resolved, its ``files`` the ids under its source the saver reads."""
    folder = _resolved(placed)
    listed = await stored_file_ownership().read_under(f"{folder.source}/")
    files = [resource_id for resource_id, _ in await records_in_reach(listed, feature=FILE_FEATURE)]
    if not files:
        raise _no_file_refusal(placed, folder.source)
    return folder.model_copy(update={"files": files})


async def pinned_template(body: AgentTemplateBody) -> AgentTemplateBody:
    """``body`` with every stored folder resolved and its ``files`` pinned, nothing else of it changed.

    ``body``'s folders each name exactly one of ``source`` or ``item`` and carry no platform member.
    An ``item`` no installed skill's entry names is refused, and a folder under which the saver
    reads no stored file is refused, each naming the folder and its body member as ``field``.
    """
    pinned: dict[str, list[StoredFolder]] = {field: [] for field, _, _ in STORED_FOLDER_FIELDS}
    for each in template_folders(body):
        pinned[each.field].append(await _pinned(each))
    return body.model_copy(update=pinned)


__all__ = ["pinned_template"]
