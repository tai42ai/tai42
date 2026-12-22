"""The one read of the per-person settings every seam makes: ``effective_limits(principal_id)``."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

from tai42_skeleton.operations.limits.defaults import (
    EnvironmentReach,
    NetworkReach,
    PersonSettingsDefaults,
    person_settings_defaults,
)
from tai42_skeleton.operations.limits.person import Person, person_of_principal
from tai42_skeleton.operations.limits.store import PersonLimitsOverride, person_limits_store


class LimitValues(BaseModel):
    """A value for each of the seven per-person settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_open_sessions: int
    max_agents: int
    max_lifetime_seconds: int
    idle_shutdown_seconds: int
    network_reach: NetworkReach
    environment_reach: EnvironmentReach
    disk_class: str | None


def values_in_effect(override: PersonLimitsOverride, defaults: PersonSettingsDefaults) -> LimitValues:
    """``override`` over the deployment ``defaults``; an empty override gives the defaults themselves."""

    def pick[T](own: T | None, default: T) -> T:
        return default if own is None else own

    return LimitValues(
        max_open_sessions=pick(override.max_open_sessions, defaults.sessions_max_open_per_person),
        max_agents=pick(override.max_agents, defaults.agents_max_per_person),
        max_lifetime_seconds=pick(override.max_lifetime_seconds, defaults.sessions_max_lifetime_seconds),
        idle_shutdown_seconds=pick(override.idle_shutdown_seconds, defaults.sessions_idle_shutdown_seconds),
        network_reach=pick(override.network_reach, defaults.sessions_network_reach),
        environment_reach=pick(override.environment_reach, defaults.agents_environment_reach),
        disk_class=pick(override.disk_class, defaults.sessions_disk_class),
    )


@dataclass(frozen=True)
class EffectiveLimits:
    """A principal's per-person settings in effect, and the person they are read for.

    ``person.principal_ids`` are the principals a seam's count runs over.
    """

    person: Person
    values: LimitValues


async def override_of(person: Person) -> PersonLimitsOverride:
    """``person``'s override; a principal that is no person's has none and reads no row."""
    if person.key is None:
        return PersonLimitsOverride()
    return await person_limits_store().get(person.key)


async def effective_limits(principal_id: str) -> EffectiveLimits:
    """The per-person settings in effect for ``principal_id``'s person — the one function every seam reads them through.

    A minted key reaches this as the principal it acts as. The person is the accounts providers'
    answer (each active provider asked once); its override, read in one row, falls to the
    deployment defaults field by field.
    """
    person = await person_of_principal(principal_id)
    override = await override_of(person)
    return EffectiveLimits(person=person, values=values_in_effect(override, person_settings_defaults()))


__all__ = ["EffectiveLimits", "LimitValues", "effective_limits", "override_of", "values_in_effect"]
