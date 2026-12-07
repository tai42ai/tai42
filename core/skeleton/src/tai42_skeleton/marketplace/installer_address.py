"""The install of an item created from an MCP server's address, and its preview.

The operation layer builds the one-item spec (:func:`~tai42_skeleton.marketplace.address_items.address_spec_document`)
after looking the address up; this flow installs it under the fleet lock as an install by ref does —
the name free, the connector rules held, the manifest patched through the one door, the attribution
row written under the name — with nothing to pip-install and no route to mount.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.plugins import PluginSpec

from tai42_skeleton.marketplace import address_items, connector_rules, notes
from tai42_skeleton.marketplace.address_items import ADDRESS_VERSION
from tai42_skeleton.marketplace.cancel_hold import run_to_end
from tai42_skeleton.marketplace.errors import InstallStateError, ManifestCollisionError
from tai42_skeleton.marketplace.installer_install import _InstallFlow
from tai42_skeleton.marketplace.manifest_patch import collisions
from tai42_skeleton.marketplace.operation_roll import guarded_operation

#: The source an install from an address records.
ADDRESS_SOURCE = "address"


class _AddressInstallFlow(_InstallFlow):
    """Install, and preview, the one-item plugin an install from an address creates."""

    async def _refuse_a_taken_name(self, name: str) -> None:
        manifest_document = self._svc().read_manifest_document()
        if await self._store.get(name) is not None:
            raise InstallStateError(f"name {name} is not free: a plugin is installed under it")
        reason = await address_items.name_taken_reason(name, manifest_document)
        if reason is not None:
            raise InstallStateError(f"name {name} is not free: {reason}")

    async def preview_address(self, name: str, spec: PluginSpec) -> dict[str, Any]:
        """What the install of ``spec`` under ``name`` would refuse, and its empty route picture, changing nothing."""
        await self._refuse_a_taken_name(name)
        manifest_document = self._svc().read_manifest_document()
        connector_rules.refuse_connector_declarations(spec, manifest_document)
        found = collisions(manifest_document, spec)
        if found:
            raise ManifestCollisionError("; ".join(found))
        return {
            "ref": name,
            "version": ADDRESS_VERSION,
            "items": [],
            "collisions": [],
            "public_routes": [],
            "new_public_routes": [],
            "requires_public_acceptance": False,
            "required_env": [],
            "missing_env": [],
            "delivery": spec.delivery,
        }

    async def install_address(self, name: str, spec: PluginSpec) -> dict[str, Any]:
        """Install ``spec`` — the item created from an address — under ``name``, aborting and unwinding on failure."""
        async with guarded_operation(self._fleet_lock, self._svc, change=f"the install of {name}") as operation:
            receipt = await self._install_address_locked(name, spec)
        receipt["reload"] = operation.settled(receipt["reload"])
        return receipt

    async def _install_address_locked(self, name: str, spec: PluginSpec) -> dict[str, Any]:
        await self._refuse_a_taken_name(name)
        manifest_document = self._svc().read_manifest_document()
        connector_rules.refuse_connector_declarations(spec, manifest_document)
        found = collisions(manifest_document, spec)
        if found:
            raise ManifestCollisionError("; ".join(found))
        apply_result, environment_notes = await run_to_end(
            self._commit_install(name, ADDRESS_VERSION, spec, ADDRESS_SOURCE, {}, {}, [], None, None, None)
        )
        return {
            "ref": name,
            "version": ADDRESS_VERSION,
            "package": None,
            "advisories": [],
            "notes": [*notes.install_notes(spec), *environment_notes],
            "reload": apply_result,
            "pip_output": None,
            "routes": [],
        }
