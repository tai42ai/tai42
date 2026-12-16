"""The host tools a sandbox test runs as a session image's commands."""

from __future__ import annotations

import shutil

import pytest


def host_tool(name: str) -> str:
    """The path of the host's ``name``; a host without it fails the case that needs it."""
    found = shutil.which(name)
    if found is None:
        pytest.fail(f"{name} is not on this host: this case runs it")
    return found
