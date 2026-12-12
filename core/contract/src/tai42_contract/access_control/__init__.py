"""Access-control contract: identity, policy/context models, and the ``Verifier`` protocol."""

from __future__ import annotations

from tai42_contract.access_control.context import (
    caller_may_read_secrets,
    get_current_user_id,
    get_request_resource,
    reset_request_resource,
    reset_request_secret_capability,
    reset_request_user_id,
    set_request_resource,
    set_request_secret_capability,
    set_request_user_id,
)
from tai42_contract.access_control.identity import (
    DISABLED_CLAIM,
    KEY_FINGERPRINT_CLAIM,
    OWNER_USER_ID_CLAIM,
    ApiKeyIdentityProvider,
    AuthIdentity,
    IdentityProvider,
    IdentityProviderSettings,
)
from tai42_contract.access_control.models import (
    API_KEY_HEADER,
    UNIVERSAL_SCOPE,
    AccessCondition,
    AccessPolicy,
    AddedPrincipalKind,
    IdentityRecord,
    JqAuthContext,
    ListedPrincipal,
    Principal,
    PrincipalKind,
    RoleDefinition,
    reads_its_own_feed,
)
from tai42_contract.access_control.verifier import Verifier

__all__ = [
    "API_KEY_HEADER",
    "DISABLED_CLAIM",
    "KEY_FINGERPRINT_CLAIM",
    "OWNER_USER_ID_CLAIM",
    "UNIVERSAL_SCOPE",
    "AccessCondition",
    "AccessPolicy",
    "AddedPrincipalKind",
    "ApiKeyIdentityProvider",
    "AuthIdentity",
    "IdentityProvider",
    "IdentityProviderSettings",
    "IdentityRecord",
    "JqAuthContext",
    "ListedPrincipal",
    "Principal",
    "PrincipalKind",
    "RoleDefinition",
    "Verifier",
    "caller_may_read_secrets",
    "get_current_user_id",
    "get_request_resource",
    "reads_its_own_feed",
    "reset_request_resource",
    "reset_request_secret_capability",
    "reset_request_user_id",
    "set_request_resource",
    "set_request_secret_capability",
    "set_request_user_id",
]
