"""Tests for scripts/pyright-all.sh — the per-member pyright sweep that reads its
members from the ci.yml member table. Hermetic: each case runs the script in a
synthetic repo tree with a stand-in ``uv`` on PATH that records every call."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "pyright-all.sh"

_CI_YML = """\
jobs:
  changes:
    steps:
      - name: Assemble
        run: |
          read -r -d '' TABLE <<'EOF' || true
          alpha|core/alpha|pkg-alpha||--extra dev --extra fast|arq|cov|
          beta|plugins/beta|pkg-beta|pkg_beta||arq|cov|ALPHA_VARIABLE
          EOF
          read -r -d '' FRONTEND <<'EOF' || true
          beta|plugins/beta|src/pkg_beta/public
          EOF
"""

# Records each call as "<cwd relative to the repo> <argv>"; a pyright run in a member
# named in FAIL_IN exits 1.
_FAKE_UV = """\
#!/usr/bin/env bash
echo "${PWD#"$REPO"/} $*" >> "$UV_CALLS"
if [ "$1" = run ] && [ -n "${FAIL_IN:-}" ] && [ "${PWD#"$REPO"/}" = "$FAIL_IN" ]; then
  exit 1
fi
"""


def _repo(tmp_path: Path, ci_yml: str) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(_SCRIPT, repo / "scripts" / "pyright-all.sh")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(ci_yml)
    for member in ("core/alpha", "plugins/beta"):
        (repo / member).mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text(_FAKE_UV)
    (bin_dir / "uv").chmod(0o755)
    return repo


def _sweep(tmp_path: Path, repo: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    calls = tmp_path / "uv-calls"
    calls.touch()
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "pyright-all.sh")],
        env={
            **os.environ,
            "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "REPO": str(repo),
            "UV_CALLS": str(calls),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result, calls.read_text().splitlines()


def test_every_row_of_the_ci_member_table_is_synced_and_checked_from_its_dir(tmp_path: Path) -> None:
    repo = _repo(tmp_path, _CI_YML)
    result, calls = _sweep(tmp_path, repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [
        f"{repo} sync --locked --package pkg-alpha --extra dev --extra fast",
        "core/alpha run --no-sync pyright",
        f"{repo} sync --locked --package pkg-beta",
        "plugins/beta run --no-sync pyright",
    ]


def test_a_failing_member_is_reported_after_every_member_ran(tmp_path: Path) -> None:
    repo = _repo(tmp_path, _CI_YML)
    result, calls = _sweep(tmp_path, repo, FAIL_IN="core/alpha")
    assert result.returncode == 1
    assert "plugins/beta run --no-sync pyright" in calls
    assert "pyright failed for 1 member(s): pkg-alpha" in result.stdout


def test_a_ci_yml_with_no_member_table_fails_loudly(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "jobs: {}\n")
    result, calls = _sweep(tmp_path, repo)
    assert result.returncode == 1
    assert "no member table found in .github/workflows/ci.yml" in result.stderr
    assert calls == []
