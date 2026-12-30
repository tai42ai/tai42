"""The runner the package ships: found beside its package, in its wheel too, and opening with one script block."""

from __future__ import annotations

import re
import shutil
import subprocess
import zipfile
from pathlib import Path

from tai42_skeleton.code_tools.compile import code_launch, shipped_runner

from ._records import code_record

_PROJECT = Path(__file__).parents[2]
_RUNNER = "tai42_skeleton/code_tools/runner/tai42_code_tool.py"


def test_the_runner_opens_with_its_one_script_block():
    runner = shipped_runner()
    assert runner.startswith("# /// script\n")
    assert len(re.findall(r"^# ///", runner, re.MULTILINE)) == 2


def test_the_launch_changes_nothing_of_the_runner_but_its_block():
    launched = code_launch(code_record(packages=["httpx==0.28.1"])).files["tai42_code_tool.py"]
    _, _, body = shipped_runner().partition("\n# ///\n")
    assert body
    assert launched.partition("\n# ///\n")[2] == body


def test_the_wheel_holds_the_runner(tmp_path: Path):
    # Built from a copy: a build writes beside its sources.
    project = tmp_path / "skeleton"
    shutil.copytree(_PROJECT / "src", project / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    for name in ("pyproject.toml", "README.md", "LICENSE", "NOTICE"):
        shutil.copy(_PROJECT / name, project)
    built = subprocess.run(
        ["uv", "build", "--wheel", "--no-sources", "--out-dir", str(tmp_path / "dist")],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert built.returncode == 0, built.stderr
    (wheel,) = (tmp_path / "dist").glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert archive.read(_RUNNER).decode() == shipped_runner()
