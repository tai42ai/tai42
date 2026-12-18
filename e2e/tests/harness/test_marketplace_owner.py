"""The marketplace registry's owner input.

Pure unit tests (no infra, no booted registry): the registry's install address is built
from ``TAI_E2E_MARKETPLACE_OWNER``, and an unset or blank owner raises before the service
claims anything.
"""

from __future__ import annotations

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


def test_the_registry_installs_from_the_owners_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    monkeypatch.setenv(_MARKETPLACE_OWNER_ENV, "acme")
    monkeypatch.setenv(marketplace._MARKETPLACE_REF_ENV, sha)
    commands: list[list[str]] = []

    def run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    service = _service(tmp_path, _Databases())
    monkeypatch.setattr(marketplace.subprocess, "run", run)
    service._install_marketplace()
    assert commands[-1][-1] == (
        f"tai42-marketplace @ git+https://github.com/acme/tai-marketplace@{sha}#subdirectory=api"
    )
