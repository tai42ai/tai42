"""The ``MODEL_REPLAY_`` settings group, read on both sides of the LangChain opt-in boundary: the replay and a kind."""

from pathlib import Path
from typing import ClassVar, Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict

from tai42_kit.settings import ReloadClass, TaiBaseSettings, settings_cache

__all__ = ["ModelReplaySettings", "model_replay_settings"]


class ModelReplaySettings(TaiBaseSettings):
    """Recording and replaying of model calls for tests, read from the ``MODEL_REPLAY_`` env namespace."""

    model_config = SettingsConfigDict(env_prefix="MODEL_REPLAY_")

    # Built models are cached with the mode they were built under, so the mode is the process's for its life.
    reload_class: ClassVar[ReloadClass] = "excluded"

    mode: Literal["off", "record", "replay"] = Field(
        default="off",
        description=(
            "``off`` calls the models. ``record`` answers a recorded call from its file, and makes and records "
            "any other. ``replay`` answers a recorded call and refuses any other; it makes no live call."
        ),
    )
    dir: Path | None = Field(
        default=None,
        description=(
            "The recordings directory; required unless the mode is ``off``. It holds prompts and answers verbatim."
        ),
    )

    @model_validator(mode="after")
    def _require_dir(self) -> Self:
        if self.mode != "off" and self.dir is None:
            raise ValueError(f"MODEL_REPLAY_MODE={self.mode} needs MODEL_REPLAY_DIR, the recordings directory")
        return self


@settings_cache
def model_replay_settings() -> ModelReplaySettings:
    """Return the process-wide :class:`ModelReplaySettings`, cached after first load."""
    return ModelReplaySettings()
