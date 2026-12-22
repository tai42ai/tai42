"""A connection is named by a setting only where it is marked ``shared`` — the rule and its one text.

The resolver of the connection a setting names refuses with it.
"""

from __future__ import annotations

from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectionRecord


def not_shared_refusal(setting: str, connection_id: str) -> str:
    """The refusal of a connection ``setting`` names that is not marked ``shared``."""
    return f"setting {setting} names connection {connection_id}, which is not shared"


def require_shared(setting: str, record: ConnectionRecord) -> None:
    """Refuse ``record`` as the connection ``setting`` names unless it is the deployment's shared one."""
    if not record.shared:
        raise ConnectionRefusedByResolverError(not_shared_refusal(setting, record.connection_id))
