"""The session's build: the files a template writes, those a version move removes, and each way it fails."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import ExecResult, SandboxError
from tai42_contract.sessions import AgentTemplate, StoredFolder

from tai42_agents.claude_code.kind.build import build_session
from tai42_agents.claude_code.kind.home import SessionCommandError, SessionHome

from ._session_runtime_fake import (
    ENGINE_HOME,
    HOME_READ,
    ExecCall,
    FakeSessionRuntime,
    FakeSessionSandbox,
    agent_template,
    exited,
)


class StoredFiles:
    """The stored files a build reads, by id; each id read is kept in ``read``."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.read: list[str] = []

    async def load_stored(self, path: str, *, with_mime: bool = True) -> tuple[bytes, str | None]:
        assert not with_mime
        self.read.append(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path], None

    def folder(self, name: str, source: str, files: dict[str, bytes]) -> StoredFolder:
        """The folder ``name`` pinned over ``files``, stored under ``source``."""
        stored = {f"{source}/{path}": data for path, data in files.items()}
        self.files.update(stored)
        return StoredFolder(name=name, source=source, files=list(stored))


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> StoredFiles:
    manager = StoredFiles()
    monkeypatch.setattr(tai42_app.storage, "resource_manager", manager)
    return manager


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_BASE_IMAGE", "registry.example/claude@sha256:" + "a" * 64)
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS", "7")


def _build(sandbox: FakeSessionSandbox, template: AgentTemplate, *previous: AgentTemplate) -> None:
    asyncio.run(build_session(FakeSessionRuntime(sandbox, template=template), SessionHome(), template, list(previous)))


def _past_the_home_read(sandbox: FakeSessionSandbox) -> list[ExecCall]:
    """The execs of a build after its first, the read of the home."""
    read_home, *execs = sandbox.execs
    assert read_home.argv == HOME_READ
    return execs


def _commands(**commands: str) -> dict[str, Any]:
    return {"slash_commands": commands}


def _removal(call: ExecCall) -> list[list[str]]:
    assert call.argv[:3] == ["python3", "-I", "-c"]
    assert (call.cwd, call.env, call.timeout_seconds) == (None, {}, 7)
    return json.loads(call.stdin or b"")


def test_a_first_build_writes_the_templates_files(stored: StoredFiles) -> None:
    sandbox = FakeSessionSandbox(files={"notes.txt": b"the person's"})
    template = agent_template(
        instructions="Answer briefly.\nSay é.",
        skills=[stored.folder("charts", "library/plots", {"SKILL.md": b"\x00\xff", "scripts/draw.py": b"pass\n"})],
        kind_folders=[stored.folder("notes", "library/notes", {"hooks/hooks.json": b"{}", "README.md": b""})],
        kind_settings=_commands(review="Review it.", plan="Plan é."),
    )
    _build(sandbox, template)
    assert sandbox.files == {
        "notes.txt": b"the person's",
        "CLAUDE.md": "Answer briefly.\nSay é.".encode(),
        ".claude/skills/charts/SKILL.md": b"\x00\xff",
        ".claude/skills/charts/scripts/draw.py": b"pass\n",
        ".claude/commands/review.md": b"Review it.",
        ".claude/commands/plan.md": "Plan é.".encode(),
    }
    [plugin] = _past_the_home_read(sandbox)
    directory = f"{ENGINE_HOME}/plugins/notes"
    assert plugin.argv == ["sh", "-c", f"mkdir -p {directory} && tar -x -C {directory}"]
    assert plugin.timeout_seconds == 7
    with tarfile.open(fileobj=io.BytesIO(plugin.stdin or b"")) as tar:
        assert sorted(tar.getnames()) == ["README.md", "hooks/hooks.json"]


@pytest.mark.parametrize("kind_settings", [{}, {"slash_commands": None}])
def test_a_template_of_instructions_alone_writes_the_agent_file_alone(kind_settings: dict[str, Any]) -> None:
    sandbox = FakeSessionSandbox()
    _build(sandbox, agent_template(kind_settings=kind_settings))
    assert sandbox.files == {"CLAUDE.md": b"Answer briefly."}
    assert _past_the_home_read(sandbox) == []


def test_a_version_that_drops_no_file_removes_nothing(stored: StoredFiles) -> None:
    sandbox = FakeSessionSandbox()
    skill = stored.folder("charts", "library/plots", {"SKILL.md": b"new"})
    moved = StoredFolder(name="charts", source="library/older", files=["library/older/SKILL.md"])
    _build(sandbox, agent_template(version=2, skills=[skill]), agent_template(skills=[moved]))
    assert _past_the_home_read(sandbox) == []
    assert sandbox.files[".claude/skills/charts/SKILL.md"] == b"new"
    assert stored.read == ["library/plots/SKILL.md"]


def test_a_version_move_names_each_dropped_file_and_each_folders_directory_inner_first(stored: StoredFiles) -> None:
    sandbox = FakeSessionSandbox()
    previous = agent_template(
        skills=[
            stored.folder("charts", "s/charts", {"SKILL.md": b"", "a/b/deep.py": b""}),
            stored.folder("kept", "s/kept", {"SKILL.md": b"", "old/gone.md": b""}),
        ],
        kind_folders=[stored.folder("notes", "p/notes", {"hooks/hooks.json": b""})],
        kind_settings=_commands(review="Review it.", plan="Plan it."),
    )
    template = agent_template(
        version=2,
        skills=[stored.folder("kept", "s/kept", {"SKILL.md": b""})],
        kind_settings=_commands(plan="Plan again."),
    )
    _build(sandbox, template, previous)
    [removal] = _past_the_home_read(sandbox)
    assert _removal(removal) == [
        [
            ".claude/commands/review.md",
            ".claude/skills/charts/SKILL.md",
            ".claude/skills/charts/a/b/deep.py",
            ".claude/skills/kept/old/gone.md",
            f"{ENGINE_HOME}/plugins/notes/hooks/hooks.json",
        ],
        [
            f"{ENGINE_HOME}/plugins/notes/hooks",
            f"{ENGINE_HOME}/plugins/notes",
            ".claude/skills/kept/old",
            ".claude/skills/kept",
            ".claude/skills/charts/a/b",
            ".claude/skills/charts/a",
            ".claude/skills/charts",
        ],
    ]


def test_the_removal_runs_before_any_write() -> None:
    sandbox = FakeSessionSandbox()
    files_at_removal: list[dict[str, bytes]] = []

    def _look(call: ExecCall) -> ExecResult:
        files_at_removal.append(dict(sandbox.files))
        return exited(0)

    sandbox.on_exec = _look
    _build(sandbox, agent_template(version=2), agent_template(kind_settings=_commands(review="Review it.")))
    assert files_at_removal == [{}]


def test_a_build_removes_in_one_command_what_any_previous_document_names_and_the_template_does_not(
    stored: StoredFiles,
) -> None:
    sandbox = FakeSessionSandbox()
    built = agent_template(
        skills=[stored.folder("charts", "s/charts", {"SKILL.md": b""})],
        kind_settings=_commands(review="Review it.", plan="Plan it."),
    )
    started = agent_template(
        version=2,
        skills=[stored.folder("drafts", "s/drafts", {"SKILL.md": b""})],
        kind_settings=_commands(draft="Draft it.", plan="Plan it."),
    )
    _build(sandbox, agent_template(version=3, kind_settings=_commands(plan="Plan again.")), built, started)
    [removal] = _past_the_home_read(sandbox)
    assert _removal(removal) == [
        [
            ".claude/commands/draft.md",
            ".claude/commands/review.md",
            ".claude/skills/charts/SKILL.md",
            ".claude/skills/drafts/SKILL.md",
        ],
        [".claude/skills/drafts", ".claude/skills/charts"],
    ]


def test_a_previous_version_past_a_bound_lowered_since_is_still_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_MAX_TURNS", "5")
    sandbox = FakeSessionSandbox()
    previous = agent_template(kind_settings={"max_turns": 50, **_commands(review="Review it.")})
    _build(sandbox, agent_template(version=2), previous)
    [removal] = _past_the_home_read(sandbox)
    assert _removal(removal) == [[".claude/commands/review.md"], []]


class DiskSandbox(FakeSessionSandbox):
    """A sandbox whose workspace is a directory of the host and whose execs run there."""

    def __init__(self, workspace: Path) -> None:
        super().__init__()
        self.workspace = workspace
        self.on_exec = self._run

    @property
    def workspace_path(self) -> str:
        return str(self.workspace)

    def _run(self, call: ExecCall) -> ExecResult:
        argv = [sys.executable, *call.argv[1:]] if call.argv[0] == "python3" else call.argv
        ended = subprocess.run(argv, cwd=self.workspace, input=call.stdin, capture_output=True, check=False)
        return ExecResult(exit_code=ended.returncode, stdout=ended.stdout.decode(), stderr=ended.stderr.decode())

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        assert not directory
        target = self.workspace / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _tree(root: Path) -> dict[str, bytes | None]:
    """Every entry under ``root``: a file's bytes, ``None`` for a directory."""
    return {str(path.relative_to(root)): None if path.is_dir() else path.read_bytes() for path in root.rglob("*")}


@pytest.fixture
def disk(tmp_path: Path) -> DiskSandbox:
    """A workspace on the disk, the session's home beside it."""
    (tmp_path / "workspace").mkdir()
    sandbox = DiskSandbox(tmp_path / "workspace")
    sandbox.home = str(tmp_path / "home")
    return sandbox


def _two_versions(stored: StoredFiles) -> tuple[AgentTemplate, AgentTemplate]:
    previous = agent_template(
        skills=[
            stored.folder("charts", "s/charts", {"SKILL.md": b"charts", "a/b/deep.py": b"deep", "turned": b"file"}),
            stored.folder("gone", "s/gone", {"SKILL.md": b"gone", "x/y.md": b"y"}),
        ],
        kind_folders=[
            stored.folder("notes", "p/notes", {"hooks/hooks.json": b"{}", "README.md": b"read"}),
            stored.folder("old", "p/old", {"plugin.json": b"{}"}),
        ],
        kind_settings=_commands(review="Review it.", plan="Plan it."),
    )
    template = agent_template(
        version=2,
        instructions="Answer at length.",
        skills=[stored.folder("charts", "s/charts-2", {"SKILL.md": b"charts 2", "turned/into.md": b"directory"})],
        kind_folders=[stored.folder("notes", "p/notes-2", {"README.md": b"read 2"})],
        kind_settings=_commands(plan="Plan again."),
    )
    return previous, template


def test_a_version_move_leaves_the_new_versions_files_and_the_persons(
    stored: StoredFiles, disk: DiskSandbox, tmp_path: Path
) -> None:
    previous, template = _two_versions(stored)
    _build(disk, previous)
    persons = {
        "workspace/report.txt": b"mine",
        "workspace/json.py": b"raise RuntimeError('the workspace is not imported')\n",
        "workspace/.claude/commands/own.md": b"mine",
        "workspace/.claude/skills/gone/x/mine.md": b"mine",
        "home/.tai42/plugins/old/data.txt": b"mine",
    }
    for path, data in persons.items():
        (tmp_path / path).write_bytes(data)
    _build(disk, template, previous)
    files = {path: data for path, data in _tree(tmp_path).items() if data is not None}
    assert files == persons | {
        "workspace/CLAUDE.md": b"Answer at length.",
        "workspace/.claude/skills/charts/SKILL.md": b"charts 2",
        "workspace/.claude/skills/charts/turned/into.md": b"directory",
        "workspace/.claude/commands/plan.md": b"Plan again.",
        "home/.tai42/plugins/notes/README.md": b"read 2",
    }
    assert not (tmp_path / "workspace/.claude/skills/charts/a").exists()
    assert not (tmp_path / "home/.tai42/plugins/notes/hooks").exists()


def test_a_dropped_folder_leaves_no_directory(stored: StoredFiles, disk: DiskSandbox, tmp_path: Path) -> None:
    previous, _ = _two_versions(stored)
    _build(disk, previous)
    _build(disk, agent_template(version=2), previous)
    assert _tree(tmp_path) == {
        "home": None,
        "home/.tai42": None,
        "home/.tai42/plugins": None,
        "workspace": None,
        "workspace/.claude": None,
        "workspace/.claude/commands": None,
        "workspace/.claude/skills": None,
        "workspace/CLAUDE.md": b"Answer briefly.",
    }


def test_what_a_person_put_in_a_dropped_paths_place_stays(
    stored: StoredFiles, disk: DiskSandbox, tmp_path: Path
) -> None:
    previous = agent_template(
        skills=[stored.folder("charts", "s/charts", {"a/one.md": b"1", "two.md": b"2", "gone.md": b"3"})]
    )
    _build(disk, previous)
    skill = tmp_path / "workspace/.claude/skills/charts"
    (skill / "a/one.md").unlink()
    (skill / "a").rmdir()
    (skill / "a").write_bytes(b"the person's file")
    (skill / "two.md").unlink()
    (skill / "two.md").mkdir()
    (skill / "gone.md").unlink()
    _build(disk, agent_template(version=2), previous)
    assert _tree(skill) == {"a": b"the person's file", "two.md": None}


def test_a_build_stopped_part_way_and_run_again_leaves_what_one_run_leaves(
    stored: StoredFiles, disk: DiskSandbox, tmp_path: Path
) -> None:
    previous, template = _two_versions(stored)
    _build(disk, previous)
    unread = stored.files.pop("p/notes-2/README.md")
    with pytest.raises(FileNotFoundError, match=r"^p/notes-2/README\.md$"):
        _build(disk, template, previous)
    stored.files["p/notes-2/README.md"] = unread
    _build(disk, template, previous)
    run_again = _tree(tmp_path)
    _build(disk, template, previous)
    assert _tree(tmp_path) == run_again
    assert run_again["home/.tai42/plugins/notes/README.md"] == b"read 2"
    assert "workspace/.claude/skills/gone" not in run_again
    assert "home/.tai42/plugins/old" not in run_again


def test_a_build_after_one_stopped_part_way_removes_what_the_stopped_version_wrote(
    stored: StoredFiles, disk: DiskSandbox, tmp_path: Path
) -> None:
    built, _ = _two_versions(stored)
    _build(disk, built)
    stopped = agent_template(
        version=2,
        skills=[stored.folder("drafts", "s/drafts", {"SKILL.md": b"drafts"})],
        kind_folders=[stored.folder("later", "p/later", {"plugin.json": b"{}"})],
        kind_settings=_commands(draft="Draft it."),
    )
    stored.files.pop("p/later/plugin.json")
    with pytest.raises(FileNotFoundError, match=r"^p/later/plugin\.json$"):
        _build(disk, stopped, built)
    assert (tmp_path / "workspace/.claude/skills/drafts/SKILL.md").exists()
    _build(disk, agent_template(version=3), built, stopped)
    assert _tree(tmp_path) == {
        "home": None,
        "home/.tai42": None,
        "home/.tai42/plugins": None,
        "workspace": None,
        "workspace/.claude": None,
        "workspace/.claude/commands": None,
        "workspace/.claude/skills": None,
        "workspace/CLAUDE.md": b"Answer briefly.",
    }


def test_a_removal_that_fails_fails_the_build_before_any_write(disk: DiskSandbox, tmp_path: Path) -> None:
    too_long = "n" * 300
    previous = agent_template(skills=[StoredFolder(name="charts", source="s", files=[f"s/{too_long}"])])
    (tmp_path / "workspace/.claude/skills/charts").mkdir(parents=True)
    with pytest.raises(SessionCommandError) as raised:
        _build(disk, agent_template(version=2), previous)
    assert str(raised.value).startswith("python3 -I -c ")
    assert str(raised.value).endswith(f"OSError: [Errno 36] File name too long: '.claude/skills/charts/{too_long}'")
    assert not (tmp_path / "workspace/CLAUDE.md").exists()


def test_a_plugins_write_that_fails_raises_its_commands_text(stored: StoredFiles) -> None:
    sandbox = FakeSessionSandbox()
    sandbox.on_exec = lambda call: exited(2, "No space left on device\n")
    template = agent_template(kind_folders=[stored.folder("notes", "p/notes", {"README.md": b""})])
    with pytest.raises(SessionCommandError) as raised:
        _build(sandbox, template)
    directory = f"{ENGINE_HOME}/plugins/notes"
    assert (
        str(raised.value)
        == f"sh -c 'mkdir -p {directory} && tar -x -C {directory}' failed (2): No space left on device"
    )


def test_a_workspace_write_the_sandbox_refuses_raises_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = FakeSessionSandbox()
    error = SandboxError("the session is gone")

    async def _refuse(path: str, data: bytes, *, directory: bool = False) -> None:
        raise error

    monkeypatch.setattr(sandbox, "put_file", _refuse)
    with pytest.raises(SandboxError) as raised:
        _build(sandbox, agent_template())
    assert raised.value is error


@pytest.mark.parametrize("field", ["skills", "kind_folders"])
def test_a_folder_with_no_pinned_files_is_refused(field: str) -> None:
    sandbox = FakeSessionSandbox()
    unpinned = agent_template(**{field: [StoredFolder(name="charts", source="s/charts")]})
    with pytest.raises(RuntimeError) as raised:
        _build(sandbox, unpinned)
    assert str(raised.value) == "the stored folder charts has no pinned files"
    with pytest.raises(RuntimeError, match=r"^the stored folder charts has no pinned files$"):
        _build(sandbox, agent_template(version=2), unpinned)
    assert [call.argv for call in sandbox.execs] == [HOME_READ, HOME_READ]


def test_a_build_in_a_session_whose_exec_holds_no_home_raises_that_cause_with_nothing_written(
    stored: StoredFiles,
) -> None:
    sandbox = FakeSessionSandbox()
    sandbox.home = None
    template = agent_template(kind_folders=[stored.folder("notes", "library/notes", {"README.md": b""})])
    with pytest.raises(SessionCommandError, match=r"^the session's exec holds no HOME$"):
        _build(sandbox, template)
    assert sandbox.files == {}
    assert [call.argv for call in sandbox.execs] == [HOME_READ]
