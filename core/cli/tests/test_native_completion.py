"""``tai completion install`` — emits the completion script the program itself answers to."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from tai42_cli import app as app_module

# The ``tai`` entry with every installed extension, and as it stands where only this client is installed.
_ENTRY = "import sys; sys.argv = ['tai']; from tai42_cli.main import main; main()"
_ENTRIES = {
    "with extensions": _ENTRY,
    "client alone": f"import importlib.metadata as m; m.entry_points = lambda **_: (); {_ENTRY}",
}


@pytest.mark.parametrize("entry", _ENTRIES)
@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_the_installed_script_s_instruction_gets_completions_from_the_program(
    tmp_path: Path, shell: str, entry: str
) -> None:
    installed = CliRunner().invoke(app_module.app, ["completion", "install", shell])
    assert installed.exit_code == 0, installed.output
    (instruction,) = set(re.findall(r"_TAI_COMPLETE=(\w+)", installed.output))

    line = {
        "COMP_WORDS": "tai too",
        "COMP_CWORD": "1",
        "_TYPER_COMPLETE_ARGS": "tai too",
        "_TYPER_COMPLETE_FISH_ACTION": "get-args",
    }
    completed = subprocess.run(
        [sys.executable, "-P", "-c", _ENTRIES[entry]],
        cwd=tmp_path,
        env={**os.environ, **line, "_TAI_COMPLETE": instruction},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert {"tools", "tool-meta"} <= set(re.findall(r"[\w-]+", completed.stdout))


def test_completion_install_rejects_unknown_shell() -> None:
    result = CliRunner().invoke(app_module.app, ["completion", "install", "powershell"])
    assert result.exit_code != 0
    assert "powershell" in result.output.lower()
