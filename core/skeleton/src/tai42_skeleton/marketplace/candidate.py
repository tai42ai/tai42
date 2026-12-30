"""The version an install, an update or their preview would put in place, and what refuses it before any change.

The preview and the operation it previews resolve and refuse through the same two steps,
:func:`resolve_candidate` and :func:`refuse_candidate`, so a clean preview is a candidate the
operation takes past these refusals.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tai42_contract.plugins import PluginSpec

from tai42_skeleton.marketplace import connector_rules, resolve
from tai42_skeleton.marketplace.client import RegistryClient
from tai42_skeleton.marketplace.compat import UpdateTargets, running_contract_version, update_targets
from tai42_skeleton.marketplace.environments.settings import require_plugins_dir
from tai42_skeleton.marketplace.errors import InstallStateError, ManifestCollisionError
from tai42_skeleton.marketplace.manifest_patch import brought_names, collisions, remove_provides
from tai42_skeleton.marketplace.pip import ensure_pip_available
from tai42_skeleton.marketplace.skill_files import require_skill_store
from tai42_skeleton.marketplace.store import InstallRecord


@dataclass(frozen=True)
class Candidate:
    """A resolved version: the registry's response, the spec and source read from it, and its pinned ``version``."""

    resolved: dict[str, Any]
    spec: PluginSpec
    source: str
    version: str


async def resolve_candidate(
    registry: RegistryClient, listing: tuple[str, str], installed: InstallRecord | None, version: str | None
) -> Candidate:
    """Resolve the version of ``listing`` to put in place: ``version``, or the one picked where it is ``None``.

    With nothing installed the registry picks. Over ``installed`` the pick is the newest
    compatible version, refused where that is not newer than the installed one. A resolved
    version equal to the installed one is refused.
    """
    if installed is not None and version is None:
        version = await _newer_version(registry, listing, installed)
    resolved = await registry.resolve(*listing, version)
    spec, source = resolve.prepare_resolved(resolved)
    pinned = resolve.require(resolved, "version")
    if installed is not None and pinned == installed.version:
        raise InstallStateError(f"{installed.ref} is already at {pinned}")
    return Candidate(resolved=resolved, spec=spec, source=source, version=pinned)


async def _newer_version(registry: RegistryClient, listing: tuple[str, str], installed: InstallRecord) -> str:
    contract = running_contract_version()
    targets = update_targets(
        await registry.versions(*listing), installed_version=installed.version, contract_version=contract
    )
    if targets.latest_compatible is None or not targets.update_available:
        reason = no_newer_version(targets, installed.version, contract)
        raise InstallStateError(f"{installed.ref} has no newer version to update to: {reason}")
    return targets.latest_compatible


def no_newer_version(targets: UpdateTargets, installed_version: str, contract: str) -> str:
    """Why ``targets`` offers no update over ``installed_version``, naming a newer version ``contract`` rules out."""
    blocked = (
        f" ({targets.incompatible_newer} exists but does not support tai42-contract {contract})"
        if targets.incompatible_newer is not None
        else ""
    )
    if targets.latest_compatible is None:
        return f"no published version supports tai42-contract {contract}{blocked}"
    return f"{installed_version} is the latest compatible version{blocked}"


async def refuse_candidate(
    spec: PluginSpec,
    installed: PluginSpec | None,
    manifest_document: dict[str, Any],
    plugins_dir: Callable[[], Path | None],
    name_holders: Callable[[Collection[str]], Awaitable[dict[str, str]]],
) -> None:
    """Refuse a ``spec`` this deployment cannot take, over the ``installed`` spec it would replace, if any.

    Refused: a ``skill`` item where no stored files are kept; a change of delivery form; for a
    packaged spec, a missing pip or an unset plugins directory; a connector declaration its
    rules refuse; an entry the manifest already holds and a name ``name_holders`` finds taken in
    the list of tools' and connectors' names, the ``installed`` spec's own set aside (its entries
    are removed from ``manifest_document``, which the caller owns).
    """
    require_skill_store(spec)
    # A packaged plugin and a descriptor-only one change different things.
    if installed is not None and (installed.package is None) != (spec.package is None):
        raise InstallStateError("delivery form changed between versions; uninstall then install")
    # A descriptor-only plugin installs nothing, so it needs neither pip nor the plugins directory.
    if spec.package is not None:
        ensure_pip_available()
        require_plugins_dir(plugins_dir())
    if installed is not None:
        remove_provides(manifest_document, installed)
    connector_rules.refuse_connector_declarations(spec, manifest_document)
    found = collisions(manifest_document, spec, await name_holders(brought_names(spec, installed)))
    if found:
        raise ManifestCollisionError("; ".join(found))
