"""The per-person settings, their resolution and administration.

They are the limits, the reaches, and whether a person shares with everyone and publishes without
going live.
Each setting has a deployment default for everyone (``defaults``) and a per-person override an
administrator writes (``store``). The subject is the person (``person``): the accounts
provider's member that owns the principal, a ``human`` principal no provider claims as a person
of one, or no person for a service principal and the deployment's own. Every seam reads the
settings through :func:`effective_limits`; the counted limits' counts are registered by their
owners (``usage``).
"""

from __future__ import annotations

from tai42_skeleton.operations.limits.count_lock import person_count_lock
from tai42_skeleton.operations.limits.defaults import (
    EnvironmentReach,
    NetworkReach,
    PersonSettingsDefaults,
    person_settings_defaults,
)
from tai42_skeleton.operations.limits.doors import (
    NO_PRINCIPAL_ACTS,
    get_my_limits,
    get_person_limits,
    set_person_limits,
)
from tai42_skeleton.operations.limits.effective import EffectiveLimits, LimitValues, effective_limits
from tai42_skeleton.operations.limits.person import Person, PersonNotFoundError
from tai42_skeleton.operations.limits.store import PersonLimitsOverride, person_limits_store
from tai42_skeleton.operations.limits.usage import CountedLimit, UsageCount, register_usage_count

__all__ = [
    "NO_PRINCIPAL_ACTS",
    "CountedLimit",
    "EffectiveLimits",
    "EnvironmentReach",
    "LimitValues",
    "NetworkReach",
    "Person",
    "PersonLimitsOverride",
    "PersonNotFoundError",
    "PersonSettingsDefaults",
    "UsageCount",
    "effective_limits",
    "get_my_limits",
    "get_person_limits",
    "person_count_lock",
    "person_limits_store",
    "person_settings_defaults",
    "register_usage_count",
    "set_person_limits",
]
