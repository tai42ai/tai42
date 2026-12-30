"""Request DTOs and the access-control-disabled refusal constants for the api-keys surface."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from tai42_contract.access_control import AccessCondition

# When access control is DISABLED by choice (``ACCESS_CONTROL_ENABLE=false``) the
# key-management surface must not operate the AC store under the synthetic admin:
# reads answer empty, writes refuse with this machine-readable reason. The
# ``-disabled`` suffix is DELIBERATE — the feature is off by choice, not
# unconfigured — distinct from the ``-not-configured`` codes of the store gates.
_DISABLED_CODE = "access-control-disabled"
_DISABLED_MESSAGE = "access control is disabled: set ACCESS_CONTROL_ENABLE=true to manage keys"


NonEmptyText = Annotated[str, Field(min_length=1)]


class ScopeUrlAdd(BaseModel):
    """Add a URL (optionally a match ``pattern``) to a scope.

    ``keep_pattern`` keeps the dynamic pattern the url holds today (a url with none gets none); it is
    refused beside a ``pattern``.
    """

    scope_id: str
    url: str
    pattern: str | None = None
    keep_pattern: bool = False


class ScopeUrlRemove(BaseModel):
    """Remove a URL from every scope that references it."""

    url: str


class ApiKeyCreate(BaseModel):
    """Create an api key for ``user_id`` with a scope set and an optional jq ``condition``.

    The ``condition`` is a templated text: inline ``content`` or a stored ``id``, plus its render
    ``kwargs``.
    """

    user_id: NonEmptyText
    description: NonEmptyText
    scopes: list[str]
    policy_data: dict[str, Any] | None = None
    condition: AccessCondition = None
    # The account that owns this key. A non-admin caller may only mint self-owned keys
    # (an explicit different owner is rejected); an admin may set any owner or None.
    owner_user_id: str | None = None


class ApiKeyEdit(BaseModel):
    """A partial api-key edit — only the fields present are overwritten.

    A null ``policy_data`` or ``condition`` clears that gate, and so does an empty ``policy_data``;
    an empty ``condition`` is refused. An empty ``scopes`` removes every scope. A null ``scopes`` is
    refused, and so is a null or empty ``description``. An edit that would leave neither a scope nor
    a condition is refused, and so is a field that is none of these.
    """

    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, min_length=1)
    scopes: list[str] | None = None
    policy_data: dict[str, Any] | None = None
    condition: AccessCondition = None

    @field_validator("description", "scopes")
    @classmethod
    def _refuse_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("must not be null; leave the field out to keep its stored value")
        return value


class KeyScopesModify(BaseModel):
    """Add and/or remove individual scopes on an api key — a granular edit of named scopes.

    Changes named scopes without replacing the whole set (the key ``edit`` door's ``scopes``
    field does a full replace).
    """

    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class ConditionValidation(BaseModel):
    """A fail-closed jq policy-condition check.

    Compile and (with a ``sample_context``) sample-evaluate a condition without persisting it.
    """

    condition: AccessCondition = None
    sample_context: dict[str, Any] | None = None


class PolicyRollback(BaseModel):
    """Re-point a user's enforced policy to a prior version."""

    version: int


class ClaimLinkCreate(BaseModel):
    """Create a one-time claim link for an existing API key.

    The ``api_key`` is a raw key the caller holds; ``ttl_seconds`` overrides the default lifetime
    (capped at the settings ceiling).
    """

    api_key: str = Field(min_length=1)
    ttl_seconds: int | None = None


class PublicRoutePin(BaseModel):
    """Pin a URL public (optionally with a dynamic match ``pattern``).

    ``keep_pattern`` keeps the dynamic pattern the url holds today (a url with none gets none); it is
    refused beside a ``pattern``.
    """

    url: str
    pattern: str | None = None
    keep_pattern: bool = False


class PublicRouteUnpin(BaseModel):
    """Unpin a public URL."""

    url: str
