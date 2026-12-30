"""Skeleton-side wiring for the kit migration framework.

The kit owns the runner (:mod:`tai42_kit.db`) and the central database registry;
this package owns the skeleton's integration: chain discovery for the skeleton and
installed plugins (:mod:`.discovery`), the boot-time schema gate every epoch build runs
over the platform chains and the chain of every plugin the manifest loads
(:mod:`.boot_gate`), and the fleet-wide advisory lock a
read-then-write takes to stay atomic across processes (:mod:`.locks`).
"""

from __future__ import annotations

from tai42_skeleton.db.boot_gate import (
    SchemaOutOfDateError,
    assert_chain_applied,
    assert_deployment_schemas_applied,
)
from tai42_skeleton.db.discovery import (
    SKELETON_COMPONENT,
    MigrationChainDiscovery,
    SkippedChain,
    all_migration_entries,
    discover_all_migration_chains,
    discover_plugin_chains,
    installed_plugin_entries,
    installed_plugin_entry,
    skeleton_migrations_dir,
)
from tai42_skeleton.db.locks import advisory_name_lock, advisory_names_lock
from tai42_skeleton.db.not_configured import not_configured_message

__all__ = [
    "SKELETON_COMPONENT",
    "MigrationChainDiscovery",
    "SchemaOutOfDateError",
    "SkippedChain",
    "advisory_name_lock",
    "advisory_names_lock",
    "all_migration_entries",
    "assert_chain_applied",
    "assert_deployment_schemas_applied",
    "discover_all_migration_chains",
    "discover_plugin_chains",
    "installed_plugin_entries",
    "installed_plugin_entry",
    "not_configured_message",
    "skeleton_migrations_dir",
]
