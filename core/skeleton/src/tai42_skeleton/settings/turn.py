"""``TAI_TURN_*`` config for the synchronous turn budget.

A wall-clock budget for one synchronous turn: every synchronous tool call holds a
live caller's connection open for its whole duration, so one generic setting bounds
them all. Read at call time through the ``settings_cache`` accessor so a ``.env``
override applied by the CLI bootstrap is honoured.
"""

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, own_model_of, settings_cache


class TurnSettings(TaiBaseSettings):
    """``TAI_TURN_*`` settings for the synchronous turn budget."""

    model_config = SettingsConfigDict(env_prefix="TAI_TURN_")

    # Wall-clock budget for one synchronous turn. None = unbounded (a slow turn is
    # indistinguishable from a hung one behind a reverse proxy); set it so expiry cancels
    # the awaiting turn and answers with a loud, typed error instead of a bare proxy 504.
    # The budget guards a live caller's held connection; a detached run (no live caller)
    # runs unbounded regardless. Expiry answers the caller loudly; an offloaded synchronous
    # tool body may still finish in the background — see the turn-budget primitive. Must be
    # positive when set.
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Wall-clock budget in seconds for one synchronous turn; unset = unbounded. "
            "The turn is cut 3 seconds before it (at half of a budget under 6 seconds), so its own "
            "failure handling runs inside the budget; a turn that does not handle the cut ends "
            "with a typed turn-exceeded error; a turn "
            "killed while parked on an unanswered question names that question "
            "in the error."
        ),
        json_schema_extra={"own_of": "tool"},
    )


class TurnOwn(own_model_of(TurnSettings)):
    """A tool's own values over the installation's :class:`TurnSettings`."""


@settings_cache
def turn_settings() -> TurnSettings:
    """The cached :class:`TurnSettings`, re-read on a settings reload."""
    return TurnSettings()
