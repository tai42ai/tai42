"""``TAI_RATE_LIMIT_*`` config for the app-level public-route rate limiter.

The limiter's COVERAGE is not configured here: it is derived from the route
registry, so every route registered ``authed=False`` is throttled and a new public
route is protected the moment it registers. What this config holds is the BUDGET —
a per-minute limit, a 10-second burst window, and an enable switch. The proxy-trust
statement the client-address resolver reads is a deployment-wide fact owned by
:mod:`tai42_kit.utils.client_address` (env ``TAI_RATE_LIMIT_TRUSTED_*``), read here
through that resolver, not declared on this config.

Budgets resolve field by field, most specific first: a ``families`` override for the
door family, else the budget the family's routes declare
(``DeclaredRouteMetadata.rate_limit_budget``), else the ``default_*`` budget. A
family is the leading fixed segments (up to two) of a route's path after /api, joined
by an underscore (``trigger``, ``universal_webhook``, ``interactions_callback``, …) —
unless the route declares its own family, which is then the name to use, named in the
docs of the plugin whose door it is. Families keep disjoint counters, so a flood on one
public route cannot exhaust another's budget.

Settings are read at call time.
"""

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import SettingsConfigDict
from tai42_contract.access_control.identity import ReadinessTarget
from tai42_contract.app import RateLimitBudget
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import TaiBaseSettings, settings_cache


class FamilyBudget(BaseModel):
    """One door family's resolved budget.

    Whether the limiter charges it at all, and the two window ceilings it charges against.
    """

    enabled: bool
    limit: int
    burst: int


class FamilyOverride(BaseModel):
    """An operator's per-family override.

    Every field is optional and an unset one falls through to the ``default_*`` budget, so tuning
    ONE window of ONE door family never restates the rest.
    """

    model_config = {"extra": "forbid"}

    enabled: bool | None = None
    limit: int | None = Field(default=None, gt=0)
    burst: int | None = Field(default=None, gt=0)


def _first_set[T](*candidates: T | None) -> T:
    """The first candidate that is not ``None``.

    The last one is always a concrete default, so a missing value is a programming error and
    raises rather than resolving to something invented.
    """
    for candidate in candidates:
        if candidate is not None:
            return candidate
    raise ValueError("no budget value resolved: the last candidate must be a concrete default")


class RateLimitRedisSettings(RedisConnectionSettings):
    """Redis holding the per-bucket fixed-window counters.

    Connection values come from the ``TAI_RATE_LIMIT_REDIS_*`` env, or the shared
    ``TAI_DEFAULT_REDIS_URL``; absent = rate limiting is OFF (pass-through).
    """

    model_config = SettingsConfigDict(env_prefix="TAI_RATE_LIMIT_")

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the rate-limit counter; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set rate "
            "limiting is off."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the rate-limit counter Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when "
            "unset."
        ),
    )

    socket_connect_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds a connect to the rate-limit counter Redis may take before the operation fails.",
    )
    socket_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds one rate-limit counter Redis command may wait for its reply before the operation fails.",
    )


class RateLimitSettings(TaiBaseSettings):
    """The ``TAI_RATE_LIMIT_*`` budget config: the counter store, the default budget and per-family overrides."""

    model_config = SettingsConfigDict(env_prefix="TAI_RATE_LIMIT_", env_nested_delimiter="__")

    # Infra: the redis connection is composed from the kit (a field, not a base),
    # so this config declares no connection fields of its own.
    redis: RateLimitRedisSettings = Field(default_factory=RateLimitRedisSettings)

    key_prefix: str = Field(default="ratelimit:", description="Prefix of every Redis key the rate limiter writes.")

    # The budget every derived door family starts from — the flood backstop a public
    # route gets with no configuration at all. Deliberately wide: it must not throttle
    # a legitimate browser fan-out (one page load is the shell plus every asset) or a
    # busy vendor webhook, and a family that needs a tighter ceiling declares it on its
    # routes (or an operator sets it in ``families``). Must be positive.
    default_enabled: bool = Field(
        default=True,
        description="Whether public routes are rate limited when neither their route nor an override says otherwise.",
    )
    default_limit: int = Field(
        default=600,
        gt=0,
        description=(
            "Requests per minute one client may make to a public route family, unless its route or an override sets "
            "another limit."
        ),
    )
    default_burst: int = Field(
        default=120,
        gt=0,
        description=(
            "Requests per 10 seconds one client may make to a public route family, unless its route or an override "
            "sets another burst."
        ),
    )

    families: dict[str, FamilyOverride] = Field(
        default_factory=dict,
        description=(
            'Per route family overrides as JSON, for example {"trigger": {"limit": 10}}, or one field at a time as '
            "TAI_RATE_LIMIT_FAMILIES__TRIGGER__LIMIT=10; an unset field keeps the family's budget. A family is "
            "the leading fixed segments (up to two) of a route's path after /api, joined by an underscore — unless the "
            "route declares its own family, which is then the name to use, named in the docs of the plugin whose door "
            "it is."
        ),
    )

    @field_validator("families")
    @classmethod
    def _validate_family_names(cls, value: dict[str, FamilyOverride]) -> dict[str, FamilyOverride]:
        """Fold family names to lower-case once.

        Env-set keys arrive in whatever case the operator typed, so they are folded here rather
        than at every lookup.
        """
        return {name.lower(): override for name, override in value.items()}

    def budget_for(self, family: str, *, declared: RateLimitBudget | None) -> FamilyBudget:
        """The budget charged to ``family``.

        Resolved most-specific first: the operator's ``families`` override, then the budget the
        family's routes declare (``declared``), then the ``default_*`` budget. Each field resolves
        independently, so an override naming only a limit keeps the declared burst.
        """
        operator = self.families.get(family, FamilyOverride())
        return FamilyBudget(
            enabled=_first_set(operator.enabled, self.default_enabled),
            limit=_first_set(operator.limit, declared.limit if declared else None, self.default_limit),
            burst=_first_set(operator.burst, declared.burst if declared else None, self.default_burst),
        )

    def any_family_enabled(self) -> bool:
        """Whether the limiter can charge ANY door family.

        False only when the default is off and no override turns a family back on. The readiness
        probe rides this to decide whether the counter store is a wired dependency.
        """
        if self.default_enabled:
            return True
        return any(override.enabled for override in self.families.values())


@settings_cache
def rate_limit_settings() -> RateLimitSettings:
    """The process-cached :class:`RateLimitSettings`."""
    return RateLimitSettings()


def readiness_targets() -> list[ReadinessTarget]:
    """The rate-limit counter Redis, when one is configured and any door family is enabled.

    The limiter's coverage is derived from the route registry, so the row rides the enable
    posture alone: a configured counter store is a wired dependency unless every door
    family is switched off.
    """
    settings = rate_limit_settings()
    if settings.any_family_enabled() and settings.redis.redis_url:
        return [ReadinessTarget("rate_limit", RedisClient, settings.redis)]
    return []
