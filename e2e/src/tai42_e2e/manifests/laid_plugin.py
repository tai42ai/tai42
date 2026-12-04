"""A stack over a laid fixture plugin: the plugin's plugins directory as the stack's, and its install row."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.feature_env import _pg_env
from tai42_e2e.plugin_layer import record_install_row

if TYPE_CHECKING:
    from tai42_e2e.plugin_layer import LaidPlugin
    from tai42_e2e.topology import StackConfig, StackResources


def with_laid_plugin(config: StackConfig, res: StackResources, laid: LaidPlugin) -> StackConfig:
    """``config`` with ``laid``'s directory as its plugins directory (``TAI_PLUGINS_DIR``).

    Where ``config`` declares the stack's default database, the plugin's install row is recorded in it
    first, since a starting server verifies its plugins directory against the install rows."""
    if _pg_env("TAI_DATABASE_DEFAULT_", res).items() <= config.env.items():
        record_install_row(res, laid.built_from, laid.plugin_yml)
    return replace(config, env={**config.env, "TAI_PLUGINS_DIR": str(laid.directory)})


__all__ = ["with_laid_plugin"]
