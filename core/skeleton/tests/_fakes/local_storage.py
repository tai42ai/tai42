"""The local-filesystem storage provider on a temporary root, as the app's provider, and the records over it.

:func:`install_local_storage` makes a ``tai42-storage-local`` provider rooted at a test's directory
the process app's storage provider; :func:`install_provider_records` then makes the stored files'
records the provider-backed store over it, as a deployment of one worker with no execution backend
and no skeleton database chooses it.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.storage import Storage
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.storage import ownership as ownership_module
from tai42_skeleton.storage.provider_records import ProviderStoredFileOwnership
from tai42_skeleton.storage.registry import StorageRegistry


def local_storage(monkeypatch: pytest.MonkeyPatch, root: Path) -> Storage:
    """A local-filesystem provider rooted at ``root``."""
    monkeypatch.setenv("STORAGE_LOCAL_ROOT_PATH", str(root))
    reset_all_settings()
    # The provider's module registers its class on the bound app at import; a throw-away registry takes it.
    with tai42_app.bound(SimpleNamespace(storage=StorageRegistry())):
        from tai42_storage_local.storage import LocalStorage
    return LocalStorage()


def install_local_storage(monkeypatch: pytest.MonkeyPatch, root: Path) -> Storage:
    """Make a local-filesystem provider rooted at ``root`` the process app's storage provider."""
    from tai42_skeleton.app import instance

    provider = local_storage(monkeypatch, root)
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    return provider


def install_provider_records(monkeypatch: pytest.MonkeyPatch) -> ProviderStoredFileOwnership:
    """Make the stored files' records the provider-backed store over the app's storage provider."""
    store = ProviderStoredFileOwnership()
    monkeypatch.setattr(ownership_module, "_choice", ownership_module._Choice(store))
    return store
