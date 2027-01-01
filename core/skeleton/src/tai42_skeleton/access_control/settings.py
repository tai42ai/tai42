"""Access-control settings: the auth gate's Redis connection and policy configuration."""

import re
from re import Pattern
from typing import Any, ClassVar

from pydantic import Field, PrivateAttr, SecretStr
from pydantic_settings import SettingsConfigDict
from tai42_contract.access_control.identity import ReadinessTarget
from tai42_kit.access_control.registry import get_identity_provider_factory
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_skeleton.access_control.path_canon import MalformedPathError, canonicalize_path, under_prefix


def _prefix_overlaps(a: str, b: str) -> bool:
    """Whether path prefixes ``a`` and ``b`` overlap.

    True when they are equal or one is nested under the other (a path-segment
    ancestor of the other).
    """
    return under_prefix(a, b) or under_prefix(b, a)


class AccessControlRedisSettings(RedisConnectionSettings):
    """Redis connection for the auth gate, composed from the kit connection shape.

    The gate runs on every request, so the connection tunes a short socket read
    timeout plus timeout-retry: a black-holed redis fails fast instead of hanging
    the auth path. Connection values come from the ``ACCESS_CONTROL_`` redis env
    (``ACCESS_CONTROL_REDIS_URL`` …); only the resilience defaults are set here.
    """

    model_config = SettingsConfigDict(env_prefix="ACCESS_CONTROL_")
    env_prefix_owned: ClassVar[bool] = True

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the access-control store; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set "
            "the auth gate has no store."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the access-control Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when unset."
        ),
    )
    socket_connect_timeout: float | None = Field(
        default=5, gt=0, description="Seconds a connect to the access-control Redis may take before the request fails."
    )
    socket_timeout: float | None = Field(
        default=5,
        description="Seconds one access-control Redis command may wait for its reply before the request fails.",
    )
    retry_on_timeout: bool = Field(
        default=True,
        description=(
            "Whether an access-control Redis command that times out is retried; with no retry attempts set, once."
        ),
    )


class AccessControlSettings(TaiBaseSettings):
    """Settings for the access-control auth gate, read from the ``ACCESS_CONTROL_`` env prefix."""

    model_config = SettingsConfigDict(env_prefix="ACCESS_CONTROL_")
    env_prefix_owned: ClassVar[bool] = True

    enable: bool = Field(
        default=True, description="Whether requests are authenticated and authorized; false leaves every route open."
    )

    auth_providers: list[str] | None = Field(
        default=None,
        description=(
            'Identity providers tried in order to recognize a credential, as a JSON list, for example ["a","b"]; '
            "the first that recognizes it wins. Unset uses every registered provider, sorted by name; an empty list "
            "is refused while access control is enabled."
        ),
    )

    # Infra: the redis connection is composed from the kit (a field, not a base),
    # so the feature config declares no connection fields of its own.
    redis: AccessControlRedisSettings = Field(default_factory=AccessControlRedisSettings)

    cache_size: int = Field(
        default=5000, description="Most users whose policies and role grants are cached in each worker."
    )
    cache_ttl_seconds: int = Field(
        default=60, description="Seconds a cached policy or role grant is kept before it is read again."
    )

    context_prefix: str = Field(
        default="ac:context:", description="Redis key prefix of each user's live policy-condition data."
    )

    # Setup-door gate keys on the AC Redis. The setup token itself and its dev-open
    # opt-out live on the separate ``SetupSettings`` (env ``TAI_SETUP_TOKEN`` /
    # ``TAI_SETUP_OPEN``); these are the shared coordination keys the gate uses. The
    # auto-token is fixed once at startup via SET NX on ``setup_token_key`` (shared across
    # workers, logged once by the winner) so ``POST /api/setup`` can initialize a fresh
    # deployment while access control is enabled and no added principal exists yet.
    setup_token_key: str = Field(
        default="ac:setup:token", description="Redis key holding the generated setup token shared by all workers."
    )

    # The mint mutex: the existence-check-and-owner-mint runs under this single AC-Redis
    # lock, so two concurrent setups can never both initialize. The TTL is a crash-safety
    # ceiling (a dead holder's lock auto-expires), never the normal release path (the door
    # deletes its own lock on completion).
    setup_lock_key: str = Field(
        default="ac:setup:lock", description="Redis key of the lock that lets only one setup initialize the deployment."
    )
    setup_lock_ttl_seconds: int = Field(
        default=10, description="Seconds the setup lock lives at most, so a crashed setup does not hold it forever."
    )

    # Per-IP brute-force backoff on wrong-token attempts (failures-only, same posture as
    # the redeem/login throttles): a run of wrong tokens from one IP escalates a capped
    # backoff lock; while locked, attempts are refused WITHOUT comparing the token, and a
    # correct token clears the counter. Redis-backed so it holds across workers.
    setup_throttle_fail_prefix: str = Field(
        default="ac:setup:fail:", description="Redis key prefix of the per-address count of wrong setup tokens."
    )
    setup_throttle_lock_prefix: str = Field(
        default="ac:setup:throttle:",
        description="Redis key prefix of the per-address lock after too many wrong setup tokens.",
    )
    setup_throttle_threshold: int = Field(
        default=5,
        description="Wrong setup tokens in a row from one address before it is locked out with growing waits.",
    )
    setup_throttle_cap_seconds: int = Field(
        default=900, description="Longest lockout in seconds after wrong setup tokens."
    )

    # The claim-link store prefix: a one-time claim record lives at
    # ``ac:claim:<sha256(token)>`` as a TTL-bound Redis STRING holding the raw key it
    # hands out. That record is the single at-rest home of a raw key in the system —
    # findable only by hash (never by the raw token), single-use, and TTL-erased — so
    # the prefix is a settings field like every other ``ac:`` family, never a literal.
    claim_prefix: str = Field(
        default="ac:claim:",
        description="Redis key prefix of one-time claim links, each stored under the hash of its token.",
    )

    claim_link_ttl_seconds: int = Field(
        default=600,
        description="Seconds a claim link lives when its creator sets no lifetime; must not exceed the maximum.",
    )
    claim_link_max_ttl_seconds: int = Field(
        default=3600, description="Longest lifetime in seconds a claim link may be given; a longer request is refused."
    )

    # A monotonically-bumped counter that gates the policy cache: every read of a
    # user's policy mixes the current value of this key into its cache key, so a
    # management edit that increments it forces a cross-worker cache miss on the
    # next read. Cheap single-key GET on the auth path; INCR on an edit.
    policy_version_key: str = Field(
        default="ac:policy_version",
        description="Redis key of the counter that invalidates every worker's policy cache when a policy changes.",
    )

    public_resource_id: str = Field(
        default="public", description="Resource id that marks a route as public, open without a credential."
    )

    # Url prefixes that are never public: the access-control management surface must not
    # be usable to de-authenticate itself. Enforced on BOTH sides — ``pin_route_public``
    # rejects a public pin of a route under one of these prefixes with a loud error, and
    # the verifier drops the public marker for a reserved-prefix request path at
    # resolution, so the control plane stays authenticated regardless of what the route
    # table holds (a pinned row, a dynamic pattern, or a direct write). A leaked or
    # coerced operator key therefore cannot durably open the control plane (including the
    # pin door and key minting) to unauthenticated callers. Routes an operator legitimately
    # pins public — an authed registered route the operator chooses to open (e.g.
    # ``/metrics``), or a path a mounted app serves that the registry does not describe —
    # live outside this set; extend it to reserve further prefixes.
    reserved_public_pin_prefixes: tuple[str, ...] = Field(
        default=("/api/auth",),
        description=(
            "URL prefixes that can never be made public, so access-control management always needs a credential."
        ),
    )

    always_public_path_prefixes: tuple[str, ...] = Field(
        default=(),
        description=(
            "URL prefixes always public, whatever the route table says, for pages served outside the registered routes "
            "(a login page); a credential on them is never checked. Must not overlap the reserved prefixes."
        ),
    )

    spa_shell_public: bool = Field(
        default=True,
        description=(
            "Whether an unmatched GET outside the API and reserved paths is public, so a deep link in the studio "
            "loads the web app shell; turn off for an API-only deployment."
        ),
    )

    reserved_operational_supplement: tuple[str, ...] = Field(
        default=("/openapi.json",),
        description=(
            "Extra paths that must stay protected and never serve the web app shell, beyond the registered routes; "
            "absolute canonical paths."
        ),
    )

    acknowledged_public_routes: tuple[str, ...] = Field(
        default=(
            "/health",
            "/ready",
            "/universal_webhook/{topic}",
            "/trigger/{token}",
            "/oauth/client-metadata.json",
            "/.well-known/oauth-protected-resource/{endpoint_path:path}",
            "/.well-known/oauth-authorization-server",
            "/{spa_path:path}",
        ),
        description=(
            "Routes outside /api allowed to be public by their own declaration; a new public route not listed "
            "here stops startup until it is added. Absolute canonical paths, templated routes by their template."
        ),
    )

    always_public_route_patterns: tuple[str, ...] = Field(
        default=(),
        description=(
            "Regular expressions of paths always public, whatever the route table says, where no fixed prefix fits; a "
            "match under a reserved prefix grants nothing."
        ),
    )

    path_patterns: dict[str, str] = Field(
        default={},
        description=(
            "Extra path rules as a JSON object mapping a regular expression to a route template: a path that "
            "fully matches takes the template's access rules. Templates must be canonical paths."
        ),
    )
    # Runtime state, never configuration: the application's AccountsAdminServices, injected
    # at startup, and the path rules compiled once at load.
    _admin: Any = PrivateAttr(default=None)
    _compiled_patterns: list[tuple[Pattern, str]] = PrivateAttr(default_factory=list)
    _compiled_always_public_route_patterns: list[Pattern] = PrivateAttr(default_factory=list)

    @property
    def admin(self) -> Any:
        """The application's AccountsAdminServices handed to accounts-provider factories, or ``None``."""
        return self._admin

    @admin.setter
    def admin(self, services: Any) -> None:
        self._admin = services

    @property
    def compiled_patterns(self) -> list[tuple[Pattern, str]]:
        """The path rules compiled at load, as (regex, route template) pairs."""
        return self._compiled_patterns

    @property
    def compiled_always_public_route_patterns(self) -> list[Pattern]:
        """The always-public route patterns compiled at load."""
        return self._compiled_always_public_route_patterns

    def model_post_init(self, __context):
        """Validate cross-field invariants and compile the path patterns after model init."""
        self._check_provider_present()
        self._check_prefix_sets_disjoint()
        self._check_operational_entries()
        self._check_claim_ttl()
        self._compile_path_patterns()
        self._compile_always_public_route_patterns()

    def resolved_auth_providers(self) -> list[str]:
        """The ordered identity-provider chain this deployment resolves credentials through.

        The explicit ``auth_providers`` override when one is set; otherwise every
        registered identity provider, name-sorted, in the generation being resolved
        (the staged one during an epoch build, else the committed one). The derived
        default is why a deployment that registers any identity provider boots without
        naming it in the env, and why the platform hard-codes no implementation name.
        """
        if self.auth_providers is not None:
            return self.auth_providers
        from tai42_kit.access_control.registry import iter_identity_provider_names_staged

        return iter_identity_provider_names_staged()

    def _check_provider_present(self) -> None:
        if self.enable and self.auth_providers == []:
            raise ValueError(
                "auth_providers is explicitly empty while access control is enabled — an enabled gate "
                "with no identity provider is a misconfiguration; leave ACCESS_CONTROL_AUTH_PROVIDERS "
                "unset to derive the chain from the registered providers, or name at least one"
            )

    def _check_prefix_sets_disjoint(self) -> None:
        # A path cannot be both never-public (reserved) and always-public: the two
        # prefix sets must be disjoint, where a prefix equal to or nested under a member
        # of the other set is an overlap. This is what lets ``resolve_resource_ids``
        # short-circuit an always-public path unconditionally — the reserved-drop can
        # never contradict it.
        for reserved in self.reserved_public_pin_prefixes:
            for always in self.always_public_path_prefixes:
                if _prefix_overlaps(reserved, always):
                    raise ValueError(
                        f"prefix {always!r} in always_public_path_prefixes overlaps reserved prefix "
                        f"{reserved!r} — a path cannot be both never-public and always-public"
                    )

    def _check_operational_entries(self) -> None:
        # The SPA-shell reserved supplement, the acknowledged-public allowlist and the
        # reserved prefixes are compared against the SAME canonical path form the resolver classifies in, so a
        # non-canonical entry could never match and would silently mis-gate. Reject any
        # entry that is not absolute, does not canonicalize to itself (a ``..``, a double or
        # a trailing slash), carries a percent-encoded byte, or overlaps an operator's always-public
        # prefix. (An ``acknowledged_public_routes`` entry under the control plane is refused
        # by the boot audit, which reads the served control-plane prefixes.)
        for field_name, entries in (
            ("reserved_operational_supplement", self.reserved_operational_supplement),
            ("acknowledged_public_routes", self.acknowledged_public_routes),
            ("reserved_public_pin_prefixes", self.reserved_public_pin_prefixes),
        ):
            for entry in entries:
                self._check_operational_entry(field_name, entry)

    def _check_operational_entry(self, field_name: str, entry: str) -> None:
        if not entry.startswith("/"):
            raise ValueError(f"{field_name} entry {entry!r} must be an absolute path starting with '/'")
        try:
            canonical = canonicalize_path(entry)
        except MalformedPathError as exc:
            raise ValueError(f"{field_name} entry {entry!r} is malformed: {exc}") from exc
        if canonical != entry:
            raise ValueError(
                f"{field_name} entry {entry!r} is not canonical (it canonicalizes to {canonical!r}) — "
                "supply the canonical form (no '.'/'..', no double or trailing slash, no percent-encoding)"
            )
        if "%" in canonical:
            # The canonical form keeps a data ``/`` or ``%`` as ``%2F``/``%25``; such an
            # escape is legitimate only inside a raw-path-matched route's key, never in a
            # reserved/acknowledged operational path (which the router serves on the
            # decoded form). An encoded byte here could match nothing — reject it.
            raise ValueError(
                f"{field_name} entry {entry!r} carries a percent-encoded byte — a reserved/acknowledged "
                "path must be a plain canonical path (no encoded slash or percent)"
            )
        for always in self.always_public_path_prefixes:
            if _prefix_overlaps(entry, always):
                raise ValueError(
                    f"{field_name} entry {entry!r} overlaps always-public prefix {always!r} — "
                    "a reserved/acknowledged path cannot also be always-public"
                )

    def _check_claim_ttl(self) -> None:
        # A claim record holds raw key material, so its lifetime must be a bounded,
        # positive window: the default is rejected if it is non-positive or exceeds the
        # hard ceiling (the two numbers a creation request is clamped against).
        if not 0 < self.claim_link_ttl_seconds <= self.claim_link_max_ttl_seconds:
            raise ValueError(
                f"claim_link_ttl_seconds ({self.claim_link_ttl_seconds}) must be > 0 and <= "
                f"claim_link_max_ttl_seconds ({self.claim_link_max_ttl_seconds})"
            )

    def _compile_path_patterns(self) -> None:
        # A template is looked up by exact url in the route table, whose urls are canonical,
        # so a non-canonical template could never match: it is refused here, loudly.
        for template in self.path_patterns.values():
            try:
                canonical = canonicalize_path(template)
            except MalformedPathError as exc:
                raise ValueError(f"path_patterns template {template!r} is malformed: {exc}") from exc
            if canonical != template:
                raise ValueError(
                    f"path_patterns template {template!r} is not canonical (it canonicalizes to {canonical!r}) "
                    "— supply the canonical form"
                )
        compiled_patterns: list[tuple[Pattern, str]] = []
        for pattern, template in self.path_patterns.items():
            try:
                compiled_patterns.append((re.compile(pattern), template))
            except re.error as exc:
                raise ValueError(f"path_patterns key {pattern!r} is not a valid regex: {exc}") from exc
        self._compiled_patterns = compiled_patterns

    def _compile_always_public_route_patterns(self) -> None:
        # Compile the always-public route patterns; an invalid regex fails loudly. The
        # reserved probes below are a SHALLOW best-effort pre-filter: they full-match each
        # reserved prefix and one child, rejecting an obviously-reserved pattern at load. A
        # deeper reserved match (e.g. ``/api/auth/x/y``) passes this load; the authoritative
        # guard is the runtime reserved check in resolution, which is subtree-wide.
        compiled_always_public: list[Pattern] = []
        for pattern in self.always_public_route_patterns:
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"always_public_route_patterns entry {pattern!r} is not a valid regex: {exc}") from exc
            for reserved in self.reserved_public_pin_prefixes:
                for probe in (reserved, f"{reserved}/x"):
                    if compiled.fullmatch(probe):
                        raise ValueError(
                            f"always_public_route_patterns entry {pattern!r} matches reserved path {probe!r} "
                            f"(under {reserved!r}) — a public pattern cannot target the never-public control plane"
                        )
            compiled_always_public.append(compiled)
        self._compiled_always_public_route_patterns = compiled_always_public


@settings_cache
def access_control_settings() -> AccessControlSettings:
    """Return the cached access-control settings."""
    return AccessControlSettings()


class SetupSettings(TaiBaseSettings):
    """The setup-door token gate, read from the ``TAI_SETUP_`` env prefix.

    Secure-by-default: with neither field set the gate is ON with an auto-generated token
    fixed once at startup (SET NX on the AC Redis, logged once) so ``POST /api/setup`` can
    initialize a fresh deployment. An operator-set ``TAI_SETUP_TOKEN`` replaces the
    auto-token; ``TAI_SETUP_OPEN`` is the only ungated config (a local/dev opt-out that
    initializes without a token), never the default.
    """

    model_config = SettingsConfigDict(env_prefix="TAI_SETUP_")

    token: SecretStr | None = Field(
        default=None,
        description=(
            "Token the setup endpoint requires to initialize a deployment; empty uses a token generated at "
            "startup and logged once."
        ),
    )
    open: bool = Field(
        default=False,
        description=(
            "Whether the setup endpoint initializes a deployment without any token; for local development only."
        ),
    )


@settings_cache
def setup_settings() -> SetupSettings:
    """Return the cached setup-door settings."""
    return SetupSettings()


def readiness_targets() -> list[ReadinessTarget]:
    """The gate's own Redis and the targets every configured identity provider declares.

    The gate reads its Redis (the policy version) on every request that is not public, so it
    is wired whenever access control is on, whatever store a provider declares for itself.
    The providers are enumerated generically through the module-level provider registry (the
    same deferred path the auth adapter and boot probe use), never naming a concrete provider
    or its store; a provider with no pingable backing store declares none, and a provider
    target on the gate's own connection is deduped by the probe. Empty when access control
    is off.
    """
    settings = access_control_settings()
    if not settings.enable:
        return []
    return [
        ReadinessTarget("access_control", RedisClient, settings.redis),
        *(
            target
            for name in settings.resolved_auth_providers()
            for target in get_identity_provider_factory(name)(settings).readiness_targets()
        ),
    ]
