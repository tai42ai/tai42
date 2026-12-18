"""Resource feature: the load/render impl over a :class:`~tai42_contract.storage.Storage`.

:class:`ResourceManager` loads content by storage ``id``, ``url``, or a raw file —
as text OR media — and renders Jinja templates fetched through the active
``Storage`` provider; ``TemplateCacheSettings`` configures the compiled-template
cache.
"""

from tai42_skeleton.template.errors import (
    ContentNotLoadableError,
    FilesNotConfiguredError,
    HolderUnreadableError,
    NoStorageProviderError,
    PartialDirectoryDeleteError,
    StoredObjectHeldError,
    StoredTextRefusedError,
)
from tai42_skeleton.template.resource_manager import ResourceManager
from tai42_skeleton.template.settings import TemplateCacheSettings, template_cache_settings

__all__ = [
    "ContentNotLoadableError",
    "FilesNotConfiguredError",
    "HolderUnreadableError",
    "NoStorageProviderError",
    "PartialDirectoryDeleteError",
    "ResourceManager",
    "StoredObjectHeldError",
    "StoredTextRefusedError",
    "TemplateCacheSettings",
    "template_cache_settings",
]
