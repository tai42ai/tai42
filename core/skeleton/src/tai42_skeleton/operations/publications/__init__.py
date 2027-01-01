"""The publications' operations: their reads, their making, their publishes, their settings and their owner's acts."""

from __future__ import annotations

from tai42_skeleton.operations.publications.app import get_publication_app
from tai42_skeleton.operations.publications.create import create_publication
from tai42_skeleton.operations.publications.offered import offer_while_publishing
from tai42_skeleton.operations.publications.ownership_acts import (
    delete_publication,
    rename_publication,
    share_publication,
    unshare_publication,
)
from tai42_skeleton.operations.publications.publish import go_live, publish_version
from tai42_skeleton.operations.publications.publishing import get_publishing
from tai42_skeleton.operations.publications.reads import (
    get_publication,
    get_publication_version,
    list_publication_versions,
    list_publications,
)
from tai42_skeleton.operations.publications.settings_write import save_publication_settings

offer_while_publishing(
    create_publication,
    delete_publication,
    get_publication,
    get_publication_app,
    get_publication_version,
    get_publishing,
    go_live,
    list_publication_versions,
    list_publications,
    publish_version,
    rename_publication,
    save_publication_settings,
    share_publication,
    unshare_publication,
)

__all__ = [
    "create_publication",
    "delete_publication",
    "get_publication",
    "get_publication_app",
    "get_publication_version",
    "get_publishing",
    "go_live",
    "list_publication_versions",
    "list_publications",
    "publish_version",
    "rename_publication",
    "save_publication_settings",
    "share_publication",
    "unshare_publication",
]
