"""Where the fake sandbox provider keeps its disks — the setting naming its root, and a persistent key's workspace and
home under it — and the one way each of its directory trees is made and removed."""

from __future__ import annotations

import os
import shutil

from tai42_contract.sandbox import SandboxError

#: The setting naming the directory the fake provider's disks and computes live under.
ROOT_SETTING = "SANDBOX_FAKE_ROOT"


def workspace_disk(root: str, workspace_key: str) -> str:
    """The persistent workspace disk of ``workspace_key`` under the provider's ``root``."""
    return os.path.join(root, f"tai-sbx-{workspace_key}")


def home_disk(root: str, workspace_key: str) -> str:
    """The persistent home disk of ``workspace_key`` under the provider's ``root``."""
    return os.path.join(root, f"tai-sbx-{workspace_key}.home")


def make_dir(path: str) -> None:
    """Make the directory ``path`` and those above it; one standing is left as it is."""
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise SandboxError(f"sandbox could not make the directory {path!r}: {exc}") from exc


def remove_tree(path: str) -> None:
    """Remove a directory tree; a missing one is the removal done, any other failure raises typed."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SandboxError(f"sandbox teardown failed to remove {path!r}: {exc}") from exc


__all__ = ["ROOT_SETTING", "home_disk", "make_dir", "remove_tree", "workspace_disk"]
