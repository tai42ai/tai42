"""The case slot: the script put last is the one the next routed start runs, beside what it imports."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tai42_e2e_fixtures.sandbox_runner import EXEC_ROUTES_SETTING, resolve_launch
from tai42_e2e_fixtures.scripted_engine.case_slot import case_slot, put_case
from tai42_e2e_fixtures.scripted_engine.routes import exec_routes
from tai42_e2e_fixtures.scripted_engine.wire import commands

pytestmark = pytest.mark.needs("no-stack", "process")


def _started() -> str:
    argv = resolve_launch([*commands.ENGINE_COMMAND, commands.Command.START])
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=True).stdout.strip()


def _case(directory: Path, text: str) -> Path:
    directory.mkdir()
    (directory / "beside.py").write_text(f"TEXT = {text!r}\n")
    script = directory / "case.py"
    script.write_text("import sys\n\nfrom beside import TEXT\n\nprint(TEXT, *sys.argv[1:])\n")
    return script


def test_each_start_runs_the_case_put_last_beside_its_own_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = case_slot(tmp_path / "storage")
    monkeypatch.setenv(EXEC_ROUTES_SETTING, json.dumps(exec_routes(slot)))
    put_case(slot, _case(tmp_path / "first", "first"))
    assert _started() == "first"
    put_case(slot, _case(tmp_path / "second", "second"))
    assert _started() == "second"


def test_a_case_whose_script_is_missing_is_refused_and_the_slot_keeps_its_own(tmp_path: Path) -> None:
    slot = case_slot(tmp_path / "storage")
    kept = _case(tmp_path / "kept", "kept")
    put_case(slot, kept)
    missing = tmp_path / "missing.py"
    with pytest.raises(FileNotFoundError) as refused:
        put_case(slot, missing)
    assert str(refused.value) == f"no case script stands at {missing}"
    assert slot.resolve() == kept.resolve()
