"""The registered storage provider, as every storage door reads it."""

from __future__ import annotations

from tai42_contract.storage import Storage

from tai42_skeleton.template.errors import NoStorageProviderError


def storage_provider() -> Storage | None:
    """The registered storage provider, or ``None`` while dead by default."""
    # The app instance imports the storage doors, which import this module.
    from tai42_skeleton.app import instance

    return instance.app.storage.provider


def require_storage_provider() -> Storage:
    """The registered provider, or a loud :class:`NoStorageProviderError` (``501``) when none is installed."""
    provider = storage_provider()
    if provider is None:
        raise NoStorageProviderError
    return provider
