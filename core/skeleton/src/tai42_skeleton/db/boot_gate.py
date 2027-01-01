"""Boot-time schema gate — refuse to build an epoch on an out-of-date database.

Every epoch build (process boot and every reload) asserts, before any manifest module
imports, that every migration chain the deployment depends on is fully applied: the
skeleton chain, the ``states`` chain, and the chain each plugin the deployment loads declares.
A pending migration, a changed file or a database ahead of the code is one loud refusal naming
every stale chain, its cause and the fix of each cause, never a half-migrated serve. Each
chain is read on its component's OWN runtime store connection (the runner grants ``SELECT``
on ``tai_schema_history`` to ``PUBLIC``), so a lesser-privileged runtime role can verify
chain state.

The refusal itself is the shared kit primitive :func:`~tai42_kit.db.assert_chain_applied`;
this module supplies the remediation wording. Which chains are on is the rule of
:mod:`tai42_skeleton.db.discovery` that ``tai db migrate`` reads too, and a plugin's chain resolves
against the directory its packaged spec is installed in, so the gate checks exactly what migrate
applies and never imports the plugin.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from tai42_kit.db import (
    SchemaOutOfDateError,
    assert_chain_applied,
    component_store_configured,
    component_store_settings,
)

from tai42_skeleton.db.discovery import (
    log_chain_skips,
    manifest_plugin_specs,
    platform_chains,
    plugin_chains,
)

if TYPE_CHECKING:
    from tai42_contract.manifest import Manifest

    from tai42_skeleton.marketplace.installed_packages import InstalledPackages

logger = logging.getLogger(__name__)

# The user-facing fix of each cause a chain is out of date for. Kit's shared gate primitive
# appends it verbatim; the wording is stable and part of the contract.
REMEDIATION = (
    "For a database ahead of the code: run the version that wrote it, or restore the database. "
    "For a changed migration file: once the database matches the new file (change it by hand if it does not), "
    "realign the history row: UPDATE tai_schema_history SET checksum = '<sha256 of the file>' "
    "WHERE component = '<component>' AND version = <N>; "
    "or, where the file is the chain's baseline, recreate that component's schema. "
    "For a pending migration: Run 'tai db migrate' to apply the pending migrations, then try again."
)

# Re-exported so importers of the gate keep a single ``SchemaOutOfDateError`` symbol
# regardless of which module they reach for; the class itself lives in kit.
__all__ = ["REMEDIATION", "SchemaOutOfDateError", "assert_chain_applied", "assert_deployment_schemas_applied"]


async def assert_deployment_schemas_applied(manifest: Manifest, installed: InstalledPackages) -> None:
    """Epoch-build gate: assert every chain the deployment of ``manifest`` depends on is applied.

    The platform chains (skeleton, ``states``) and the chain of every plugin a deployment of
    ``manifest`` loads, checked together so one :class:`SchemaOutOfDateError` names every stale chain.
    A chain whose component is off is logged with the line ``tai db migrate`` reports, and not checked.
    ``installed`` is the :func:`~tai42_skeleton.marketplace.compat.distribution_map` snapshot
    the build takes after the plugin layer is on ``sys.path``. Run in ``BootMixin.start()``
    before any store read and before any manifest module imports, so a pending chain refuses
    with its fix and a plugin never runs against tables its chain has not
    created.
    """
    platform = platform_chains(settings_for=component_store_settings, store_configured=component_store_configured)
    plugins = plugin_chains(
        manifest_plugin_specs(manifest, installed).values(),
        settings_for=component_store_settings,
        store_configured=component_store_configured,
    )
    log_chain_skips(logger, "schema gate", [*platform.skipped, *plugins.skipped])
    await assert_chain_applied([*platform.entries, *plugins.entries], remediation=REMEDIATION)
