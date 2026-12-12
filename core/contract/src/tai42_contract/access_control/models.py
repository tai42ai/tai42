"""Access-control data models: the stored shapes for identities, policies, and roles."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, ConditionMixin, TemplatedText, expression_annotation

UNIVERSAL_SCOPE: Final = "*"
"""The resource wildcard: a scope set holding it covers every resource id."""

AddedPrincipalKind = Literal["human", "service"]
"""The kinds an administrator or an accounts provider adds: ``human`` and ``service``."""

PrincipalKind = Literal[AddedPrincipalKind, "deployment"]
"""A principal's kind.

``human`` authenticates through an accounts provider; ``service`` holds keys only; ``deployment`` is the
deployment's own: the one principal with access control off and, with it on, the principal the stdio
transport serves as.
"""


def reads_its_own_feed(kind: PrincipalKind) -> bool:
    """Whether a principal of ``kind`` reads the notifications addressed to it on its own feed.

    A ``service`` principal's are read by the administrators on the deployment-wide feed.
    """
    return kind != "service"


API_KEY_HEADER: Final = "x-api-key"
"""The request header an api key may travel in (header lookup is case-insensitive)."""

PATH_COVERAGE_VECTORS: Final[tuple[dict[str, str | bool], ...]] = (
    {"prefix": "/api/a", "path": "/api/a", "covered": True},
    {"prefix": "/api/a", "path": "/api/a/b", "covered": True},
    {"prefix": "/api/a", "path": "/api/a/b/c", "covered": True},
    {"prefix": "/api/a", "path": "/api/ab", "covered": False},
    {"prefix": "/api/a/b", "path": "/api/a", "covered": False},
    {"prefix": "/api/a", "path": "/api/b", "covered": False},
    {"prefix": "/api/A", "path": "/api/a/b", "covered": False},
    {"prefix": "/api/a", "path": "/api", "covered": False},
)
"""Conformance rows for path coverage over canonical paths: a path is covered by a prefix when it
is the prefix itself or a path-segment descendant (``path == prefix or path.startswith(prefix + "/")``)."""

PATTERN_OPEN_PREFIX_VECTORS: Final[tuple[dict[str, str | None], ...]] = (
    {"pattern": "^/api/x/.*$", "open_prefix": "/api/x/"},
    {"pattern": "^/api/x/.*", "open_prefix": "/api/x/"},
    {"pattern": "^/api/x.*$", "open_prefix": "/api/x"},
    {"pattern": "/api/x/.*$", "open_prefix": None},
    {"pattern": "^/api/x/$", "open_prefix": None},
    {"pattern": "^/api/x/.+$", "open_prefix": None},
    {"pattern": "^.*$", "open_prefix": None},
    {"pattern": "^/api/(a|b)/.*$", "open_prefix": None},
    {"pattern": "^/api/x/[0-9]+.*$", "open_prefix": None},
    {"pattern": r"^/api/x\.y/.*$", "open_prefix": None},
    {"pattern": r"^/app/my\-slug/.*$", "open_prefix": None},
    {"pattern": "^/app/my_slug1/.*$", "open_prefix": "/app/my_slug1/"},
)
"""Conformance rows for the open prefix the server serves beside a stored route pattern: only an
anchored open wildcard over a metacharacter-free literal (``^<literal>.*``, ``$`` optional) has one,
meaning every path starting with the literal matches; every other pattern has none (``None``)."""

# The access-control surfaces' STRICT-TRUE override of the generic condition
# payload. Unlike the truthy surfaces (hook registration, backend callbacks), the
# enforcer admits a policy/role condition ONLY when it evaluates to boolean
# ``true`` — see ``tai42_skeleton.access_control.policy.PolicyEnforcer.enforce``,
# where ``result is not True`` DENIES — so any other value, INCLUDING any other
# truthy result (a non-empty string, a number, an object), gates access off. The
# jq string evaluates over the dumped :class:`JqAuthContext`; its known top-level
# keys are glossed so an author writes against the real shape.
_ACCESS_CONDITION_ANNOTATION: dict[str, Any] = {
    EXPRESSION_ANNOTATION_KEY: expression_annotation(
        label="condition",
        blurb="the auth context (a dumped JqAuthContext)",
        keys=[
            ("sub", "the caller's subject id"),
            ("scopes", "the caller's granted scopes"),
            ("identity", "who the caller is — the token's identity claims"),
            ("policy", "the caller's static policy data"),
            ("context", "dynamic environment data for this decision"),
            ("request", "the operation being authorized"),
            ("system", "caller-supplied time/constants (e.g. the current epoch)"),
        ],
        returns="EXACTLY boolean true to allow; any other value — including any other truthy result — DENIES",
    )
}

AccessCondition = Annotated[TemplatedText | None, Field(json_schema_extra=_ACCESS_CONDITION_ANNOTATION)]
"""An access-control jq ``condition`` field type, carrying the STRICT-TRUE expression annotation.

Every surface that stores, edits, validates or reads back a policy condition the enforcer
evaluates declares its field (or flat parameter) with this type, so each generated schema
glosses the same input document and result rule."""


class IdentityRecord(BaseModel):
    """Schema for an api-key identity record. Represents purely WHO the user is.

    ``owner_user_id`` names the principal the key belongs to and is REQUIRED:
    every api key belongs to a principal, so a stored api-key record always
    carries it. Other fields (email, org_id, description, …) ride as identity
    claims.
    """

    user_id: str
    owner_user_id: str

    # Extra fields (email, org_id, etc.) are treated as identity claims
    model_config = ConfigDict(extra="allow")


class Principal(BaseModel):
    """A principal: the unit of identity and authority every credential belongs to.

    ``user_id`` is the id the access-control policy row is keyed by. ``kind`` is
    ``human`` (authenticates through an accounts provider), ``service`` (holds
    keys only, never logs in interactively) or ``deployment`` (the deployment's
    own, which the stdio transport serves as). ``display_name`` is the operator-
    facing label. ``created_by`` is the principal id that created this one,
    ``None`` for the owner the setup door creates, or the platform's own id in the
    ``system:`` namespace for the deployment's own, which the platform seeds at boot.
    ``disabled`` turns off every credential the principal owns.
    ``created_at`` is timezone-aware (UTC).
    """

    model_config = ConfigDict(extra="forbid")

    user_id: str
    kind: PrincipalKind
    display_name: str
    created_by: str | None = None
    disabled: bool = False
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _ensure_tz_aware(cls, value: datetime) -> datetime:
        # A naive created_at compared against an aware now() raises TypeError at
        # use time; reject it here and normalize to UTC.
        if value.tzinfo is None:
            raise ValueError("created_at must be timezone-aware (UTC)")
        return value.astimezone(UTC)


class ListedPrincipal(Principal):
    """A principal as the principals listing answers it: its record and the role it holds.

    ``role`` is the administrators' role where the principal's policy is an administrator's,
    else the role its policy was written from, else ``None`` (a policy set directly).
    """

    role: Annotated[str, Field(min_length=1)] | None


class AccessPolicy(ConditionMixin):
    """Schema for data stored at 'ac:policy:{user_id}'. Represents WHAT the user can do (permissions & logic)."""

    scopes: list[str] = Field(default_factory=list)

    # Static data required for policy decisions (e.g., {"plan_limit": 100})
    policy_data: dict[str, Any] = Field(default_factory=dict)

    # ``condition`` is inherited from ConditionMixin but redeclared here solely to
    # refine the vendor annotation with this surface's STRICT-TRUE fact (see
    # ``AccessCondition``): the enforcer allows only on boolean true.
    condition: AccessCondition = None


class RoleDefinition(ConditionMixin):
    """An operator-authored role: the one validated shape every access-control surface shares.

    Shared by the enforcer / membership-check, the management operations, and the generated
    Studio SDK.

    A role composes TWO layers. Layer 1 is a KEPT jq security base — carried on
    the ``condition`` field (from ``ConditionMixin``) so the body round-trips it,
    but NEVER authored through the grant map: the seed sets it (admin → ``None``,
    editor/viewer → their base jq) and a new role inherits it from its
    ``base_tier``. Layer 2 is the editable ``grants`` — a per-tag ACCESS LEVEL
    map (feature-group TAG name → ``none``/``read``/``write``) naming the role's
    level on each feature group. An absent tag means level ``none`` (deny).
    """

    name: str
    description: str

    # The scope layer; seeded roles stay on the universal scope and differ only by the jq base.
    scopes: list[str] = Field(default_factory=lambda: [UNIVERSAL_SCOPE])

    # The security posture a NEW role inherits its jq base (Layer 1) from —
    # "editor"/"viewer"; "admin" is reserved. Optional: the seeded roles carry
    # their own `condition` directly. The `condition` field (the jq base) comes from
    # ConditionMixin; it is redeclared below only to carry the STRICT-TRUE annotation.
    base_tier: str | None = None

    # Same STRICT-TRUE override as AccessPolicy.condition: the enforcer admits this
    # jq base only when it evaluates to boolean true (see AccessCondition).
    condition: AccessCondition = None

    # The reserved/admin tier: everything, jq base None, grant map skipped at
    # enforce. Mutually exclusive with a non-empty `grants` map (see below).
    allow_all: bool = False

    # The editable Layer-2 grant map: feature-group TAG name → the role's ACCESS
    # LEVEL on that group. An absent tag is treated as `none` (deny) by the
    # enforcer; a tag explicitly mapped to `none` is a valid stored no-access.
    # An EMPTY map is a valid, fully-locked-among-grantable-surfaces role — it is
    # NOT allow-all.
    grants: dict[str, Literal["none", "read", "write"]]

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        # A stable identifier: the assignment key and the versioned store's
        # (kind, name) key component. No whitespace, no path separators.
        if not value:
            raise ValueError("role name must be a non-empty stable identifier")
        if any(char.isspace() for char in value):
            raise ValueError(f"role name must not contain whitespace: {value!r}")
        if "/" in value or "\\" in value:
            raise ValueError(f"role name must not contain path separators: {value!r}")
        return value

    @field_validator("grants")
    @classmethod
    def _check_grants(cls, value: dict[str, str]) -> dict[str, str]:
        # Only the KEYS (tag names) are checked here; each VALUE is already
        # constrained to none/read/write by the Literal type, which rejects an
        # unknown level loudly at construction.
        for tag in value:
            if not tag:
                raise ValueError("grant tag must be a non-empty feature-group name")
            if any(char.isspace() for char in tag):
                raise ValueError(f"grant tag must not contain whitespace: {tag!r}")
        return value

    @model_validator(mode="after")
    def _check_allow_all_exclusive(self) -> RoleDefinition:
        # An allow-all/admin tier grants every feature group, so it carries no
        # per-tag map — the two are mutually exclusive.
        if self.allow_all and self.grants:
            raise ValueError("an allow_all role must carry an empty grants map (mutually exclusive)")
        return self


class JqAuthContext(BaseModel):
    """The unified JSON object passed to JQ for evaluation."""

    # Standard Claims
    sub: str = "anon"
    scopes: list[str] = Field(default_factory=list)

    # IDENTITY: Who they are (mapped from AccessToken.claims)
    identity: dict[str, Any] = Field(default_factory=dict)

    # POLICY: Static rules assigned to them (from AccessPolicy)
    policy: dict[str, Any] = Field(default_factory=dict)

    # CONTEXT: Dynamic environment data (from Redis ac:context:...)
    context: dict[str, Any] = Field(default_factory=dict)

    # REQUEST: The current operation
    request: dict[str, Any] = Field(default_factory=dict)

    # SYSTEM: caller-supplied time/constants (e.g. {"time": <epoch seconds>})
    system: dict[str, float] = Field(default_factory=dict)
