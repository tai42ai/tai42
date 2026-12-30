"""The resolver's answer: a connection handed out at the moment of use."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection


def resolved_connection(
    connection_id: str,
    connector_id: str,
    *,
    token: str | None = None,
    fields: dict[str, str] | None = None,
    way: str | None = None,
    enabled_sub_services: list[str] | None = None,
) -> ResolvedConnection:
    """A private connection of ``connector_id``: ``oauth`` with its ``token``, else ``form`` with its ``fields``."""
    made = datetime(2026, 1, 1, tzinfo=UTC)
    return ResolvedConnection(
        id=connection_id,
        connector_id=connector_id,
        connector_display_name=connector_id.capitalize(),
        way=way or ("key" if token is None else "signin"),
        kind="form" if token is None else "oauth",
        owner="alice",
        shared=False,
        enabled_sub_services=enabled_sub_services or [],
        single=True,
        created_at=made,
        credential_written_at=made,
        credential=ConnectionCredential(
            access_token=None if token is None else SecretStr(token),
            fields={key: SecretStr(value) for key, value in (fields or {}).items()},
        ),
    )
