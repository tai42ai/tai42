"""Slim client install — ``tai42-cli`` + ``tai42-contract`` ONLY, no server.

The remote half of the ``tai`` command must operate a booted stack while installed
on its own. This builds the ``tai42-contract`` and ``tai42-cli`` wheels, installs
ONLY those into a fresh venv (the server package is absent), and drives the slim
``tai`` against the CLI-coverage stack: a remote read answers, ``auth whoami`` answers,
``version --json`` lists ``tai42-cli`` and NOT ``tai42-skeleton``, a pure-remote
``config`` command works, and the server-contributed commands (``serve``,
``config lint``) are simply absent.

The full-tree CLI file (``test_cli_against_stack``) still covers the workspace ``tai``
with the server installed; this leg is the standalone-install contract.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai

pytestmark = pytest.mark.needs("cli", "setting:slim-venv")

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def slim_tai(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the client + contract wheels, install ONLY them into a fresh venv, and
    return the slim ``tai`` console script (the server package is never installed)."""
    wheels_dir = tmp_path_factory.mktemp("slim-wheels")
    for package in ("tai42-contract", "tai42-cli"):
        built = subprocess.run(
            ["uv", "build", "--package", package, "--wheel", "--out-dir", str(wheels_dir)],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert built.returncode == 0, f"uv build {package} failed:\n{built.stderr}"

    venv_dir = tmp_path_factory.mktemp("slim-venv")
    made = subprocess.run(
        ["uv", "venv", "--python", "3.13", str(venv_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert made.returncode == 0, f"uv venv failed:\n{made.stderr}"

    venv_python = venv_dir / "bin" / "python"
    wheels = [str(path) for path in sorted(wheels_dir.glob("*.whl"))]
    # Install the two local wheels by path; their third-party deps resolve normally,
    # but tai42-skeleton is not among them, so it is never pulled in.
    installed = subprocess.run(
        ["uv", "pip", "install", "--python", str(venv_python), *wheels],
        capture_output=True,
        text=True,
        check=False,
    )
    assert installed.returncode == 0, f"slim install failed:\n{installed.stderr}"

    tai = venv_dir / "bin" / "tai"
    assert tai.exists(), "the slim install did not provide the 'tai' console script"
    return tai


def _run(tai: Path, stack: TaiStack, cwd: Path, *args: str, json_flag: bool = True) -> subprocess.CompletedProcess[str]:
    """Run the slim ``tai`` against the stack as its root token's caller, in ``cwd``."""
    assert stack.auth_token is not None, "the CLI stack must be seeded with a root token"
    return run_tai(stack.origin(stack.port_a), stack.auth_token, cwd, *args, json_flag=json_flag, tai=tai)


@pytest.mark.needs("kind:identity", "setting:seeded-access-control", "setting:tool:generate_uuid")
def test_slim_client_reads_remote(slim_tai: Path, cli_stack: TaiStack, tmp_path: Path) -> None:
    tools = _run(slim_tai, cli_stack, tmp_path, "tools", "list", json_flag=False)
    assert tools.returncode == 0, tools.stderr
    assert "generate_uuid" in tools.stdout, tools.stdout


@pytest.mark.needs("kind:identity", "setting:seeded-access-control")
def test_slim_client_auth_whoami_answers(slim_tai: Path, cli_stack: TaiStack, tmp_path: Path) -> None:
    whoami = _run(slim_tai, cli_stack, tmp_path, "auth", "whoami")
    assert whoami.returncode == 0, whoami.stderr
    assert whoami.stdout.strip(), whoami.stdout


@pytest.mark.needs("kind:identity", "setting:seeded-access-control")
def test_slim_client_pure_remote_config_works(slim_tai: Path, cli_stack: TaiStack, tmp_path: Path) -> None:
    # A pure-remote config command works against the stack (contrast with the absent
    # offline ``config lint`` below).
    env_get = _run(slim_tai, cli_stack, tmp_path, "config", "env", "get")
    assert env_get.returncode == 0, env_get.stderr


@pytest.mark.needs("no-stack")
def test_slim_version_lists_cli_not_skeleton(slim_tai: Path, cli_stack: TaiStack, tmp_path: Path) -> None:
    result = _run(slim_tai, cli_stack, tmp_path, "version")
    assert result.returncode == 0, result.stderr
    packages = {row["package"] for row in json.loads(result.stdout)}
    assert "tai42-cli" in packages
    assert "tai42-skeleton" not in packages


@pytest.mark.needs("no-stack")
def test_slim_client_lacks_server_command(slim_tai: Path, cli_stack: TaiStack, tmp_path: Path) -> None:
    serve = _run(slim_tai, cli_stack, tmp_path, "serve", "--help")
    assert serve.returncode != 0
    assert "No such command" in serve.stderr


@pytest.mark.needs("no-stack")
def test_slim_client_lacks_offline_config_lint(slim_tai: Path, cli_stack: TaiStack, tmp_path: Path) -> None:
    lint = _run(slim_tai, cli_stack, tmp_path, "config", "lint", "--help")
    assert lint.returncode != 0
    assert "No such command" in lint.stderr
