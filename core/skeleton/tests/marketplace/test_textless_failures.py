"""A marketplace step whose failure gives no text: the operation's error or row tells the failure's type."""

from __future__ import annotations

import importlib.metadata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from tai42_skeleton.marketplace import client as client_module
from tai42_skeleton.marketplace import pip as pip_module
from tai42_skeleton.marketplace.environments import change
from tai42_skeleton.marketplace.errors import InstallUnwindError, RegistryUnreachableError

from .._textless_errors import textless_errors
from ._installer_fakes import Harness
from ._specs import make_spec


@textless_errors
def test_an_unwind_that_failed_names_both_failures(error: Exception) -> None:
    name = type(error).__name__
    assert str(InstallUnwindError(error, error)) == (
        f"install step failed ({name}); the unwind then also failed ({name}) — the environment was left "
        "partially changed"
    )


@textless_errors
async def test_an_upgrade_that_raises_is_its_row_s_detail(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    harness = Harness()
    harness.store.preload(make_spec(name="broken"), version="1.0.0")
    harness.registry.versions_map = {"tai42/broken": error}
    (row,) = (await harness.installer().upgrade_all()).results
    assert (row["outcome"], row["detail"]) == ("failed", type(error).__name__)


@textless_errors
async def test_an_artifact_s_fetch_that_raises(
    error: Exception, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def raises(url: str) -> Any:
        raise error

    monkeypatch.setattr(pip_module, "fetch_url", raises)
    url = "https://github.com/acme/notes/archive/v1.tar.gz"
    with pytest.raises(RegistryUnreachableError) as unreachable:
        await pip_module.fetch_verified_artifact("acme-notes", "1.0.0", url, "0" * 64, tmp_path)
    assert str(unreachable.value) == f"failed to fetch the github artifact at {url}: {type(error).__name__}"


async def test_a_registry_whose_transport_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def raises(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadTimeout("")

    @asynccontextmanager
    async def opened(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(request=raises)

    monkeypatch.setattr(client_module, "client_ctx", opened)
    registry = client_module.RegistryClient("https://registry.example")
    with pytest.raises(RegistryUnreachableError) as unreachable:
        await registry._request("GET", "/x")
    assert str(unreachable.value) == "marketplace registry unreachable at https://registry.example: ReadTimeout"


def test_an_unused_build_s_deletion_that_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def raises(environment: Any) -> None:
        raise PermissionError

    monkeypatch.setattr(change, "remove_environment", raises)
    changed = cast(Any, SimpleNamespace(build=None, environment=SimpleNamespace(root="/plugins/x"), notes=[]))
    assert change.EnvironmentChange.finish(changed) == [
        "could not delete the unused plugin builds under /plugins/x: PermissionError"
    ]
