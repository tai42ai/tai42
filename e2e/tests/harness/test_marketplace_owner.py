"""The marketplace registry's owner input and the install from that owner's repo.

No infra and no booted registry: the registry's install address is built from
``TAI_E2E_MARKETPLACE_OWNER``, an unset or blank owner raises before the service claims
anything, and the install gets the named commit from a local repository standing in for the
owner's.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_e2e import marketplace
from tai42_e2e.marketplace import _MARKETPLACE_OWNER_ENV, MarketplaceService, _marketplace_git_url

pytestmark = pytest.mark.needs("no-stack")


class _Databases:
    """Records the databases a service creates."""

    def __init__(self) -> None:
        self.created: list[str] = []

    def create_empty_db(self, name: str) -> None:
        self.created.append(name)


def _service(root: Path, databases: _Databases) -> MarketplaceService:
    infra = cast(Any, SimpleNamespace(pg=databases))
    return MarketplaceService(infra, root, index_url="http://127.0.0.1:1")


def test_owner_builds_the_install_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_MARKETPLACE_OWNER_ENV, "acme")
    assert _marketplace_git_url() == "https://github.com/acme/tai-marketplace"


def test_unset_owner_raises_naming_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_MARKETPLACE_OWNER_ENV, raising=False)
    with pytest.raises(RuntimeError, match="TAI_E2E_MARKETPLACE_OWNER"):
        _marketplace_git_url()


@pytest.mark.parametrize("blank", ["", "  ", "\t\n"])
def test_blank_owner_raises_naming_the_env(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv(_MARKETPLACE_OWNER_ENV, blank)
    with pytest.raises(RuntimeError, match="TAI_E2E_MARKETPLACE_OWNER"):
        _marketplace_git_url()


def test_service_without_an_owner_raises_before_it_creates_a_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(_MARKETPLACE_OWNER_ENV, raising=False)
    databases = _Databases()
    with pytest.raises(RuntimeError, match="TAI_E2E_MARKETPLACE_OWNER"):
        _service(tmp_path, databases)
    assert databases.created == []


# A build backend with no requirement of its own, so the install reaches no package index.
_BUILD_BACKEND = """
import zipfile


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = "tai42_marketplace-1-py3-none-any.whl"
    info = "tai42_marketplace-1.dist-info"
    with zipfile.ZipFile(f"{wheel_directory}/{name}", "w") as wheel:
        wheel.write("registry_commit.py")
        wheel.writestr(f"{info}/METADATA", "Metadata-Version: 2.1\\nName: tai42-marketplace\\nVersion: 1\\n")
        wheel.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
        wheel.writestr(f"{info}/RECORD", "")
    return name
"""
_PYPROJECT = """
[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]

[project]
name = "tai42-marketplace"
version = "1"
"""


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=alice", "-c", "user.email=alice@example.com"]
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(repo: Path, label: str) -> str:
    """Commit the registry package whose module names ``label``; return the commit's sha."""
    (repo / "api" / "registry_commit.py").write_text(f"print({label!r})\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "--message", label)
    return _git(repo, "rev-parse", "HEAD")


def test_the_registry_installs_a_commit_no_branch_reaches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = tmp_path / "served" / "tai-marketplace"
    (repo / "api").mkdir(parents=True)
    (repo / "api" / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    (repo / "api" / "backend.py").write_text(_BUILD_BACKEND, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    _git(repo, "init", "--quiet", "--initial-branch", "main")
    _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    _commit(repo, "on main")
    _git(repo, "checkout", "--quiet", "-b", "topic")
    sha = _commit(repo, "on a deleted branch")
    _git(repo, "checkout", "--quiet", "main")
    _git(repo, "branch", "--quiet", "-D", "topic")
    assert _git(repo, "for-each-ref", "--contains", sha) == ""

    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.parent.as_uri()}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/acme/")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv(_MARKETPLACE_OWNER_ENV, "acme")
    monkeypatch.setenv(marketplace._MARKETPLACE_REF_ENV, sha)
    monkeypatch.setattr(marketplace, "_registry_venv_dir", lambda: tmp_path / "venv")
    _service(tmp_path, _Databases())._install_marketplace()

    installed = subprocess.run(
        [str(marketplace._registry_python()), "-m", "registry_commit"], capture_output=True, text=True, check=True
    )
    assert installed.stdout == "on a deleted branch\n"
