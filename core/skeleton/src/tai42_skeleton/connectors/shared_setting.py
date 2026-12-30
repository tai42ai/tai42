"""A setting names a connection only where it is ``shared`` — the rule, and what a setting's reader refuses with."""

from __future__ import annotations

from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionRecord
from tai42_kit.ownership import held_name_gone


def missing_refusal(connection_id: str) -> str:
    """The refusal of a connection a setting names that nothing stands under."""
    return held_name_gone(CONNECTION_KIND.noun.one, connection_id)


def not_shared_refusal(connection_id: str) -> str:
    """The refusal of a connection a setting names that is not ``shared``."""
    return f"connection {connection_id} is not shared"


def require_shared(record: ConnectionRecord) -> None:
    """Refuse ``record`` as the connection a setting names unless it is a shared one."""
    if not record.shared:
        raise ConnectionRefusedByResolverError(not_shared_refusal(record.connection_id))
