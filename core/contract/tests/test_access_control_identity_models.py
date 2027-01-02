"""Tests for the ``Principal``, ``IdentityRecord`` and ``AuthorizationServerMetadata`` contract shapes.

``Principal`` is the unit of identity every credential belongs to; ``IdentityRecord``
is the stored api-key record, which now declares a REQUIRED ``owner_user_id`` because
every api key belongs to a principal; ``AuthorizationServerMetadata`` is what a provider
that runs an authorization server answers about it. These pin the validated shape, its defaults, and
its fail-loud validation — not any store or enforcement (skeleton).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from tai42_contract.access_control import (
    AuthIdentity,
    AuthorizationServerMetadata,
    IdentityProvider,
    IdentityRecord,
    Principal,
)


def test_principal_exported_from_package():
    from tai42_contract.access_control import Principal as Exported

    assert Exported is Principal


def test_principal_minimal_and_defaults():
    principal = Principal(
        user_id="usr-1",
        kind="human",
        display_name="Alice",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert principal.created_by is None
    assert principal.disabled is False


def test_principal_kind_is_a_closed_enum():
    with pytest.raises(ValidationError):
        Principal.model_validate(
            {
                "user_id": "usr-1",
                "kind": "robot",
                "display_name": "Alice",
                "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            }
        )


def test_principal_forbids_unknown_keys():
    with pytest.raises(ValidationError):
        Principal.model_validate(
            {
                "user_id": "usr-1",
                "kind": "service",
                "display_name": "Batch runner",
                "created_at": datetime(2026, 1, 1, tzinfo=UTC),
                "nonsense": True,
            }
        )


def test_principal_created_at_is_required():
    with pytest.raises(ValidationError):
        Principal.model_validate({"user_id": "usr-1", "kind": "human", "display_name": "Alice"})


def test_principal_rejects_naive_created_at():
    with pytest.raises(ValidationError):
        Principal(
            user_id="usr-1",
            kind="human",
            display_name="Alice",
            created_at=datetime(2026, 1, 1),  # naive
        )


def test_principal_normalizes_created_at_to_utc():
    plus_two = timezone(timedelta(hours=2))
    principal = Principal(
        user_id="usr-1",
        kind="human",
        display_name="Alice",
        created_at=datetime(2026, 1, 1, 12, tzinfo=plus_two),
    )
    assert principal.created_at.tzinfo is UTC
    assert principal.created_at == datetime(2026, 1, 1, 10, tzinfo=UTC)


def test_identity_record_requires_owner_user_id():
    with pytest.raises(ValidationError):
        IdentityRecord.model_validate({"user_id": "usr-1-key"})


def test_identity_record_carries_owner_and_extra_claims():
    # Records are built from the provider's stored dict; extra keys ride as claims.
    record = IdentityRecord.model_validate(
        {"user_id": "usr-1-key", "owner_user_id": "usr-1", "email": "a@x.test", "description": "laptop"}
    )
    assert record.owner_user_id == "usr-1"
    # Extra fields ride as identity claims (extra="allow").
    assert record.model_dump()["email"] == "a@x.test"
    assert record.model_dump()["description"] == "laptop"


_SERVER_METADATA = {
    "authorization_endpoint": "https://public.example/authorize",
    "token_endpoint": "https://public.example/token",
    "response_types_supported": ["code"],
    "grant_types_supported": ["authorization_code"],
    "code_challenge_methods_supported": ["S256"],
    "token_endpoint_auth_methods_supported": ["none"],
    "client_id_metadata_document_supported": True,
}


def test_authorization_server_metadata_carries_its_fields():
    assert AuthorizationServerMetadata.model_validate(_SERVER_METADATA).model_dump() == _SERVER_METADATA


@pytest.mark.parametrize("field", list(_SERVER_METADATA))
def test_authorization_server_metadata_requires_every_field(field: str):
    with pytest.raises(ValidationError, match=field):
        AuthorizationServerMetadata.model_validate({k: v for k, v in _SERVER_METADATA.items() if k != field})


def test_authorization_server_metadata_forbids_unknown_keys():
    with pytest.raises(ValidationError, match="issuer"):
        AuthorizationServerMetadata.model_validate({**_SERVER_METADATA, "issuer": "https://public.example"})


def test_a_provider_runs_no_authorization_server_by_default():
    class _Provider(IdentityProvider):
        async def validate_token(self, token: str) -> AuthIdentity | None:
            return None

    assert _Provider().authorization_server_metadata() is None
