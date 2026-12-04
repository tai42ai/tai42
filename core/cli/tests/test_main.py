"""The ``tai`` console-script entry: import-light at top level, and the CLI it runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib.metadata import entry_points
from importlib.metadata import version as package_version
from pathlib import Path

from tai42_contract.backend.runtime import PROCESS_PRELUDE_ENV


def _python(*args: str, cwd: Path) -> str:
    env = dict(os.environ)
    env.pop(PROCESS_PRELUDE_ENV, None)
    completed = subprocess.run(
        [sys.executable, "-P", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def test_both_console_scripts_target_an_entry_module_that_imports_neither_the_cli_nor_the_contract(
    tmp_path: Path,
) -> None:
    scripts = {ep.name: ep for ep in entry_points(group="console_scripts") if ep.name in ("tai", "tai42")}
    assert set(scripts) == {"tai", "tai42"}
    assert scripts["tai"].value == scripts["tai42"].value
    entry = scripts["tai"]

    out = _python(
        "-c",
        "import importlib, json, sys; "
        f"module = importlib.import_module({entry.module!r}); "
        f"target = getattr(module, {entry.attr!r}); "
        "print(json.dumps({"
        "'loaded': sorted(m for m in ('tai42_cli.app', 'tai42_contract', 'typer', 'click') if m in sys.modules), "
        "'callable': callable(target)}))",
        cwd=tmp_path,
    )
    assert json.loads(out) == {"loaded": [], "callable": True}


def test_main_builds_and_runs_the_cli_on_the_process_arguments(tmp_path: Path) -> None:
    out = _python("-c", "from tai42_cli.main import main; main()", "version", cwd=tmp_path)
    assert "tai42-cli" in out
    assert package_version("tai42-cli") in out
