"""The database the versioned-document store needs to be ready."""

from tai42_contract.access_control.identity import ReadinessTarget
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_configured, component_store_settings

from tai42_skeleton.db.discovery import SKELETON_COMPONENT


def readiness_targets() -> list[ReadinessTarget]:
    """The versioned-document store's database, when it is configured."""
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    return [ReadinessTarget("versioning", PostgresClient, component_store_settings(SKELETON_COMPONENT))]
