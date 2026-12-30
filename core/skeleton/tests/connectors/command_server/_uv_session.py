"""A sandbox session whose ``uv`` is the host's, so a code tool is locked and run as it ships.

``uv`` resolves against the package index, in the cache of whoever runs the test.
"""

from __future__ import annotations

import os
import posixpath
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tai42_contract.sandbox import ExecResult
from tai42_kit.sandbox.session import PathEntry

from .conftest import RecordingSession


class UvSession(RecordingSession):
    """The session whose ``uv`` is the host's, run over the files of the directory's parent."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._emptied: set[str] = set()
        self._host_parent = Path()

    def _host_directory(self, cwd: str) -> Path:
        parent = self._host_parent = Path(tempfile.mkdtemp())
        for path, content in self._held(posixpath.dirname(cwd)).items():
            held = parent / path
            held.parent.mkdir(parents=True, exist_ok=True)
            held.write_bytes(content)
        directory = parent / posixpath.basename(cwd)
        directory.mkdir(exist_ok=True)
        return directory

    def take_back(self) -> None:
        """Have the workspace hold what the newest process left of its directory and of what lies beside it."""
        parent = posixpath.dirname(self.started_in[-1])
        for path in self._held(parent):
            del self.files[posixpath.join(parent, path)]
        for left in self._host_parent.rglob("*"):
            path = posixpath.join(parent, left.relative_to(self._host_parent).as_posix())
            if left.is_file():
                self.files[path] = left.read_bytes()
            elif not any(left.iterdir()):
                self._emptied.add(path)

    async def _stat(self, path: str) -> PathEntry | None:
        # The files alone show no directory that holds none.
        return await super()._stat(path) or (PathEntry("directory", None) if path in self._emptied else None)

    def _host_argv(self, argv: Sequence[str], cwd: str, host_directory: Path) -> list[str]:
        # An argument names a file by its path in the workspace, whose part beside ``cwd`` lies beside its stand-in.
        beside = f"{posixpath.join(self.workspace_path, posixpath.dirname(cwd))}/"
        return [
            str(host_directory.parent / argument.removeprefix(beside)) if argument.startswith(beside) else argument
            for argument in argv
        ]

    def _host_env(self) -> dict[str, str]:
        cache = subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True, check=True).stdout.strip()
        # The home the session sets holds neither the cache nor an interpreter.
        return {"PATH": os.environ["PATH"], "UV_CACHE_DIR": cache, "UV_PYTHON": sys.executable}

    def _held(self, cwd: str) -> dict[str, bytes]:
        """The files of ``cwd`` by their path there."""
        inside = f"{posixpath.join(self.workspace_path, cwd)}/"
        return {path.removeprefix(inside): held for path, held in self.files.items() if path.startswith(inside)}

    def _run(self, cmd: list[str], stdin: bytes) -> ExecResult:
        if cmd[0] != "uv":
            return super()._run(cmd, stdin)
        self.ran.append(cmd)
        directory = self._host_directory(self._cwd)
        ran = subprocess.run(cmd, cwd=directory, env=self._host_env(), capture_output=True, text=True, check=False)
        for path in directory.iterdir():
            self.files[self._at(path.name)] = path.read_bytes()
        return ExecResult(exit_code=ran.returncode, stdout=ran.stdout, stderr=ran.stderr)
