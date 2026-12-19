"""The fake provider's durable disks, made and removed through the kit's disk pair, which needs no ledger."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxError

from .conftest import fake_spec, fixture_module

_KEY = "disks"


@pytest.fixture
def sandbox(tmp_path: Path) -> Any:
    return fixture_module().FakeSandbox(root=str(tmp_path.resolve()))


async def test_a_disk_that_cannot_be_made_leaves_no_disk_this_call_made(
    sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fixture_module()
    make_dir = module.make_dir

    def make_all_but_the_home(path: str) -> None:
        if path == sandbox.home_disk(_KEY):
            raise SandboxError("no space")
        make_dir(path)

    monkeypatch.setattr(module, "make_dir", make_all_but_the_home)
    with pytest.raises(SandboxError, match=r"^no space$"):
        await sandbox._ensure_disks(_KEY, fake_spec(_KEY, "persistent"))

    assert not os.path.exists(sandbox.workspace_disk(_KEY))


async def test_a_disk_that_cannot_be_removed_raises_and_the_other_is_still_removed(
    sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fixture_module()
    await sandbox._ensure_disks(_KEY, fake_spec(_KEY, "persistent"))
    remove_tree = module.remove_tree

    def remove_all_but_the_workspace(path: str) -> None:
        if path == sandbox.workspace_disk(_KEY):
            raise SandboxError("held")
        remove_tree(path)

    monkeypatch.setattr(module, "remove_tree", remove_all_but_the_workspace)
    with pytest.raises(SandboxError, match=r"^held$"):
        await sandbox._remove_disks(_KEY)

    assert os.path.isdir(sandbox.workspace_disk(_KEY))
    assert not os.path.exists(sandbox.home_disk(_KEY))
