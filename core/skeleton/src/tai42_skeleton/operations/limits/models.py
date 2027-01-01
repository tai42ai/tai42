"""The wire shapes of the limits doors' answers: a person's own figures, and a person's override."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from tai42_skeleton.operations.limits.defaults import EnvironmentReach, NetworkReach
from tai42_skeleton.operations.limits.effective import LimitValues
from tai42_skeleton.operations.limits.store import PersonLimitsOverride


class CountedLimitFigure(BaseModel):
    """A counted limit in effect and how much of it the person uses now."""

    model_config = ConfigDict(extra="forbid")

    limit: int
    used: int


class MyLimits(BaseModel):
    """The caller's per-person settings in effect, the counted ones with the caller's current counts."""

    model_config = ConfigDict(extra="forbid")

    max_open_sessions: CountedLimitFigure
    max_agents: CountedLimitFigure
    max_lifetime_seconds: int
    network_reach: NetworkReach
    environment_reach: EnvironmentReach
    share_with_everyone: bool
    max_publications: CountedLimitFigure
    max_apps: CountedLimitFigure
    max_publication_version_bytes: int
    publish_not_live: bool


class PersonLimits(BaseModel):
    """A person's row key, override (fields absent where a default applies), the defaults and the effective values."""

    model_config = ConfigDict(extra="forbid")

    person: str
    override: PersonLimitsOverride
    defaults: LimitValues
    effective: LimitValues


__all__ = ["CountedLimitFigure", "MyLimits", "PersonLimits"]
