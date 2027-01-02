"""The refusal of a versioned-document read or write on a deployment with no skeleton database."""

from __future__ import annotations

from typing import Final

from tai42_kit.db import component_store_configured

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.not_configured import not_configured_message
from tai42_skeleton.operations.errors import NotSupportedError

#: The refusal's machine-readable code.
VERSIONING_NOT_CONFIGURED_CODE: Final = "versioning-not-configured"


def require_versioned_store() -> None:
    """Raise a 501 :class:`NotSupportedError` where the versioned-document store is not configured.

    A capability the deployment lacks, never a transient 503.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(
            not_configured_message("versioned-document store"), extra={"code": VERSIONING_NOT_CONFIGURED_CODE}
        )


__all__ = ["VERSIONING_NOT_CONFIGURED_CODE", "require_versioned_store"]
