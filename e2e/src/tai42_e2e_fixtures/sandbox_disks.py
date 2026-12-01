"""Where the fake sandbox provider keeps its disks: the setting naming its root, and a persistent key's workspace
and home disks under it."""

from __future__ import annotations

import os

#: The setting naming the directory the fake provider's disks and computes live under.
ROOT_SETTING = "SANDBOX_FAKE_ROOT"


def workspace_disk(root: str, workspace_key: str) -> str:
    """The persistent workspace disk of ``workspace_key`` under the provider's ``root``."""
    return os.path.join(root, f"tai-sbx-{workspace_key}")


def home_disk(root: str, workspace_key: str) -> str:
    """The persistent home disk of ``workspace_key`` under the provider's ``root``."""
    return os.path.join(root, f"tai-sbx-{workspace_key}.home")


__all__ = ["ROOT_SETTING", "home_disk", "workspace_disk"]
