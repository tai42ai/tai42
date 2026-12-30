"""The storage provider the app's generations hold in a test."""

from __future__ import annotations

from functools import wraps
from inspect import unwrap

import pytest
from tai42_contract.storage import Storage


def install_app_storage(monkeypatch: pytest.MonkeyPatch, provider: Storage | None) -> None:
    """Make ``provider`` the storage of the process app's standing generation and of each one any app builds later.

    This stands in for a configuration that names ``provider``'s module at every start and reload of the
    test. ``None`` is an app without a stand-in: the standing generation holds no storage, and each later one
    is built by the app's own build alone, holding what that build and the modules it imports give it.
    A later call replaces an earlier one.
    """
    from tai42_skeleton.app import instance
    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.app.serving_core import ServingCore

    build = unwrap(TaiMCP._build_serving_core)

    @wraps(build)
    def built(app: TaiMCP) -> ServingCore:
        core = build(app)
        monkeypatch.setattr(core._storage_registry, "_provider", provider)
        return core

    monkeypatch.setattr(TaiMCP, "_build_serving_core", build if provider is None else built)
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
