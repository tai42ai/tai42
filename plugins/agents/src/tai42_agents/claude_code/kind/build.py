"""The files a template puts into a session: written at a build, and removed at the build that no longer names them.

The build owns each file by its path alone, never a directory: whatever else a person put into the
workspace or the home stays as it is, inside a template's own skill or plugin as anywhere.
"""

from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass
from typing import Final

from tai42_contract.agent_kinds import SessionRuntime
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SessionSandbox
from tai42_contract.sessions import AgentTemplate, StoredFolder

from tai42_agents.claude_code.declaration import ClaudeCodeDeclaration, plugin_directory
from tai42_agents.claude_code.kind.home import SessionHome, run_session_command, write_home_tree
from tai42_agents.claude_code.settings import deployment_settings

_AGENT_FILE: Final = "CLAUDE.md"
_COMMANDS_DIRECTORY: Final = ".claude/commands"

# Removes the files, then the directories that are empty by then. What a person put in a removed path's
# place, a directory for a file or a file for a directory, is theirs and stays.
_REMOVAL: Final = """\
import errno, json, os, sys
files, directories = json.load(sys.stdin)
for remove, paths, stays in (
    (os.remove, files, (errno.ENOENT, errno.ENOTDIR, errno.EISDIR)),
    (os.rmdir, directories, (errno.ENOENT, errno.ENOTDIR, errno.ENOTEMPTY)),
):
    for path in paths:
        try:
            remove(path)
        except OSError as error:
            if error.errno not in stays:
                raise
"""

# Isolated, so that no module of the workspace, the directory it runs in, is imported in a standard one's place.
_REMOVAL_COMMAND: Final = ("python3", "-I", "-c", _REMOVAL)


@dataclass(frozen=True)
class _WrittenFolder:
    """A stored folder where the build writes it: the id of each stored file, by its path under ``directory``."""

    directory: str
    files: dict[str, str]

    def paths(self) -> set[str]:
        return {f"{self.directory}/{path}" for path in self.files}


def _written_folder(directory: str, folder: StoredFolder) -> _WrittenFolder:
    if folder.files is None:
        raise RuntimeError(f"the stored folder {folder.name} has no pinned files")
    return _WrittenFolder(directory, {file_id.removeprefix(f"{folder.source}/"): file_id for file_id in folder.files})


def _skills(template: AgentTemplate) -> list[_WrittenFolder]:
    return [_written_folder(f"{ClaudeCodeDeclaration.skills_path}/{skill.name}", skill) for skill in template.skills]


def _plugins(template: AgentTemplate, home: str) -> list[_WrittenFolder]:
    return [_written_folder(plugin_directory(home, folder.name), folder) for folder in template.kind_folders]


def _slash_commands(template: AgentTemplate) -> dict[str, str]:
    """Each slash command's text by the path of its file.

    Read as the save validated it: a bound the deployment lowered since would refuse an older version here.
    """
    commands: dict[str, str] = template.kind_settings.get("slash_commands") or {}
    return {f"{_COMMANDS_DIRECTORY}/{name}.md": text for name, text in commands.items()}


def _written_paths(template: AgentTemplate, home: str) -> set[str]:
    """Every file a build of ``template`` writes: the workspace's by relative path, the home's by absolute path."""
    folders = [*_skills(template), *_plugins(template, home)]
    return {_AGENT_FILE, *_slash_commands(template)}.union(*(folder.paths() for folder in folders))


def _directories_of(folder: _WrittenFolder, removed: set[str]) -> set[str]:
    """The directories of ``folder``, itself among them, that held a file of ``removed``."""
    directories: set[str] = set()
    for path in folder.paths() & removed:
        directory = posixpath.dirname(path)
        while directory != folder.directory:
            directories.add(directory)
            directory = posixpath.dirname(directory)
        directories.add(directory)
    return directories


async def _remove_dropped_files(
    sandbox: SessionSandbox,
    home: str,
    template: AgentTemplate,
    previous: list[AgentTemplate],
    *,
    timeout_seconds: float,
) -> None:
    """Remove each file only the documents of ``previous`` name, and each folder's directory this leaves empty."""
    named = set[str]().union(*(_written_paths(document, home) for document in previous))
    dropped = named - _written_paths(template, home)
    if not dropped:
        return
    folders = [folder for document in previous for folder in [*_skills(document), *_plugins(document, home)]]
    directories = set[str]().union(*(_directories_of(folder, dropped) for folder in folders))
    # A directory sorts before what is under it, so the reverse order empties the inner ones first.
    paths = [sorted(dropped), sorted(directories, reverse=True)]
    await run_session_command(
        sandbox, _REMOVAL_COMMAND, stdin=json.dumps(paths).encode(), timeout_seconds=timeout_seconds
    )


async def _stored_bytes(file_id: str) -> bytes:
    data, _ = await tai42_app.storage.resource_manager.load_stored(file_id, with_mime=False)
    return data


async def build_session(
    rt: SessionRuntime, session_home: SessionHome, template: AgentTemplate, previous: list[AgentTemplate]
) -> None:
    """Write ``template``'s files, after removing those only the documents of ``previous`` name.

    A build stopped part-way leaves, run again with the same ``previous``, what one run leaves.
    """
    sandbox = rt.sandbox
    timeout_seconds = deployment_settings().exec_timeout_seconds
    home = await session_home.read(sandbox, timeout_seconds=timeout_seconds)
    await _remove_dropped_files(sandbox, home, template, previous, timeout_seconds=timeout_seconds)
    await sandbox.put_file(_AGENT_FILE, template.instructions.encode())
    for skill in _skills(template):
        for path, file_id in skill.files.items():
            await sandbox.put_file(f"{skill.directory}/{path}", await _stored_bytes(file_id))
    for path, text in _slash_commands(template).items():
        await sandbox.put_file(path, text.encode())
    for plugin in _plugins(template, home):
        tree = {path: await _stored_bytes(file_id) for path, file_id in plugin.files.items()}
        await write_home_tree(sandbox, plugin.directory, tree, timeout_seconds=timeout_seconds)


__all__ = ["build_session"]
