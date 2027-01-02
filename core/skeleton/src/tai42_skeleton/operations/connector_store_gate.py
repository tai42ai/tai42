"""The refusal of a connection or vendor-app act on a deployment with no connector store or no usable sealing key."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from tai42_kit.db import component_store_configured

from tai42_skeleton.connectors.oauth.crypto import ConnectorKeyConfigError
from tai42_skeleton.connectors.store.client_store import ConnectorStoreNotConfiguredError
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.not_configured import not_configured_message
from tai42_skeleton.operations.errors import NotSupportedError

_NOT_CONFIGURED_CODE = "connectors-not-configured"


def require_connector_store() -> None:
    """Refuse with the named 501 ``connectors-not-configured`` while the connector store is not configured."""
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(not_configured_message("connector store"), extra={"code": _NOT_CONFIGURED_CODE})


@contextmanager
def connector_store_refusals() -> Iterator[None]:
    """Run the block with the refusal of a store or a key this deployment does not have raised as a named ``501``."""
    try:
        yield
    except ConnectorStoreNotConfiguredError as exc:
        raise NotSupportedError(str(exc), extra={"code": _NOT_CONFIGURED_CODE}) from exc
    except ConnectorKeyConfigError as exc:
        raise NotSupportedError(str(exc), extra={"code": exc.code}) from exc


__all__ = ["connector_store_refusals", "require_connector_store"]
