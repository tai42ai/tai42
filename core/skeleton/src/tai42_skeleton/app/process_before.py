"""The process outside the serving generation as a config build found it, for its discard to put back.

A build applies the proposed env and imports the config's modules in the process the live generation
serves from, so it changes state no generation owns. The owner of such state gives what it holds and
takes it back; :class:`ProcessBefore` composes them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from tai42_kit.logging import RedactionRegistrations, redaction_registrations, restore_redaction_registrations
from tai42_kit.settings import (
    SettingsRegistrations,
    reset_all_settings,
    restore_settings_registrations,
    settings_registrations,
)

from tai42_skeleton.app.applied_env import applied_env_keys, restore_env
from tai42_skeleton.app.cached_modules import CachedModules
from tai42_skeleton.config.deployment_env import describe_env_readers


@dataclass(frozen=True)
class ProcessBefore:
    """What a build changes of the process outside its own generation, as it stood before the build."""

    env: dict[str, str]
    applied_keys: set[str]
    settings: SettingsRegistrations
    redaction: RedactionRegistrations
    activated_layer: str | None
    cached_modules: CachedModules

    @classmethod
    def taken(cls) -> ProcessBefore:
        """The process as it stands now."""
        from tai42_skeleton.marketplace.environments.activate import activated_layer

        return cls(
            env=dict(os.environ),
            applied_keys=set(applied_env_keys()),
            settings=settings_registrations(),
            redaction=redaction_registrations(),
            activated_layer=activated_layer(),
            cached_modules=CachedModules.taken(),
        )

    def put_back(self) -> None:
        """Make the process as it stood when this was taken; every settings value is read again."""
        from tai42_skeleton.marketplace.environments.activate import restore_activated_layer

        restore_env(self.env, self.applied_keys)
        restore_settings_registrations(self.settings)
        restore_redaction_registrations(self.redaction)
        describe_env_readers()
        reset_all_settings()
        restore_activated_layer(self.activated_layer)
        self.cached_modules.put_back()
