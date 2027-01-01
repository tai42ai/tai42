"""Kit base for env-sourced settings groups."""

import json
from pathlib import Path
from typing import Any, ClassVar

from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from tai42_kit.settings.env_file import DEFAULT_ENV_FILE, TaiDotEnvSettingsSource, env_file_in_effect
from tai42_kit.settings.field_values import ENV_IGNORE_EMPTY, ReloadClass
from tai42_kit.settings.judged_env import reading_settings_env
from tai42_kit.settings.registration import _register


class TaiBaseSettings(BaseSettings):
    """Base for env-configurable settings groups; concrete subclasses self-register.

    A settings class reads the env file named by its ``tai_env_file`` class attribute
    (default ``.env``), unless that file is the ``file`` config mode's stored env; the file
    is parsed once per file identity. A subclass that sets ``model_config['env_file']`` is
    refused at import.
    """

    # The env file is named by ``tai_env_file`` and read by the kit's dotenv source,
    # which serves one parse per file identity; the framework's own source reads
    # nothing (``env_file=None``). ``only_existing`` resolves the fields only: the
    # unmatched dotenv keys it skips are what ``extra="ignore"`` discards.
    # ``model_config`` merges down the MRO, so subclasses inherit this.
    model_config = SettingsConfigDict(
        env_file=None,
        dotenv_filtering="only_existing",
        validate_default=True,
        env_ignore_empty=ENV_IGNORE_EMPTY,
        extra="ignore",
    )

    # The env file this group reads, relative to the working directory; ``None``
    # reads none. Read only if it exists (absent under K8s, where the cluster
    # injects env vars) and is not the stored env (``env_file_in_effect``).
    tai_env_file: ClassVar[str | Path | None] = DEFAULT_ENV_FILE

    # Group-level reload disposition, read with inheriting ``getattr`` semantics
    # so a subclass inherits its base's declaration. A group is ``hot`` unless it
    # declares ``recycle`` or ``excluded``.
    reload_class: ClassVar[ReloadClass] = "hot"

    # When True, every env name under this group's ``env_prefix`` must name a
    # field of a registered group with that prefix; an unknown name is refused at
    # boot and on every env write (``tai42_kit.settings.owned_prefix``). Read with
    # inheriting ``getattr`` semantics.
    env_prefix_owned: ClassVar[bool] = False

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Have the env source read the settings env, and put the kit's cached dotenv source in the dotenv slot.

        The env source reads the env judged in the current context, else the process's
        (:func:`~tai42_kit.settings.judged_env.settings_env`). The dotenv source reads
        ``tai_env_file``, or no file when that file is the stored env or its reads are suspended
        (:func:`~tai42_kit.settings.env_file.env_file_in_effect`). Every other option of the dotenv
        source is read from ``settings_cls.model_config``, as the framework's own source reads it.
        """
        dotenv = TaiDotEnvSettingsSource(
            settings_cls,
            env_file=env_file_in_effect(cls.tai_env_file),
            _init_state=dotenv_settings._init_state,
        )
        return (init_settings, reading_settings_env(env_settings), dotenv, file_secret_settings)

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """Self-register each concrete subclass with fields as an env-configurable group."""
        # Runs after pydantic has built the model (``model_fields`` populated) —
        # unlike ``__init_subclass__``, which fires before. Every concrete
        # subclass self-registers as an env-configurable group.
        super().__pydantic_init_subclass__(**kwargs)
        # The kit's dotenv source reads ``tai_env_file``; a ``model_config`` env file
        # would be read by nothing, so declaring one is refused at import.
        if cls.model_config.get("env_file") is not None:
            raise TypeError(
                f"{cls.__qualname__}: tai42 settings declare their env file with the 'tai_env_file' "
                "class attribute; model_config['env_file'] is not read"
            )
        # Own-attribute check (not ``getattr``): a concrete subclass of an
        # excluded abstract base still registers, since the flag is not inherited
        # into the subclass ``__dict__``. A ``ClassVar`` is the pydantic-safe way
        # to carry this — a leading-underscore attr would be swallowed as a
        # private attribute and inherited via ``__private_attributes__``.
        if cls.__dict__.get("registry_exclude") is True:
            return
        # No fields → no group to register.
        if not cls.model_fields:
            return
        _register(cls)

    def with_fallbacks(self, user_config: dict) -> dict:
        """Return a dict with defaults added for missing keys (never override user config)."""
        defaults = self.model_dump(exclude_none=True)
        return {**defaults, **(user_config or {})}  # user_config always wins on conflict

    def load_with_fallbacks(self, user_config: str) -> dict:
        """Parse ``user_config`` JSON (or empty) and merge it over the defaults."""
        return self.with_fallbacks(json.loads(user_config) if user_config else {})
