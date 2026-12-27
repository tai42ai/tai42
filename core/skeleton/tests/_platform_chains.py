"""The platform's own migration chains applied to the live database a test runs on."""

from __future__ import annotations

from tai42_kit.db import apply_migrations, component_migrator_settings, component_store_configured

from tai42_skeleton.db.discovery import platform_chains


async def apply_platform_chains() -> None:
    """Apply every chain the platform owns, on the migrator identity; a chain whose database is not configured fails."""
    chains = platform_chains(settings_for=component_migrator_settings, store_configured=component_store_configured)
    assert not chains.skipped, f"no database is configured for {[chain.component for chain in chains.skipped]}"
    await apply_migrations(chains.entries)
