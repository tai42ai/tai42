"""The installed agent kinds: each registered by the import of its item's module, with its item's one line.

A registration reads the kind's declaration and its item together — the item packaged with the
kind's class, ``<top_level>/tai-plugin.yml`` — so a refused declaration fails the import and the
plugin cannot load. An epoch build registers into a staged generation promoted with every other
per-generation global; the serving reads are the committed one's.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.agent_kinds import AgentKind, kind_registration_refusals
from tai42_contract.plugins import PluginItem, PluginItemKind
from tai42_kit.registry import StagedGeneration

from tai42_skeleton.app.mount_map import packaged_spec_for_module


@dataclass(frozen=True, slots=True)
class InstalledKind:
    """One installed kind: its declaration and the one line its item's manifest gives it."""

    kind: AgentKind
    description: str


_GENERATION: StagedGeneration[dict[str, InstalledKind]] = StagedGeneration(dict)


def kind_item(kind: AgentKind) -> PluginItem:
    """The ``agent-kind`` item named ``kind.name`` in the spec packaged beside the kind's class.

    A kind no packaged spec names as its item raises ``ValueError``: a kind is a plugin item.
    """
    module = type(kind).__module__
    spec = packaged_spec_for_module(module)
    if spec is not None:
        for item in spec.provides:
            if item.kind is PluginItemKind.AGENT_KIND and item.name == kind.name:
                return item
    top_level = module.partition(".")[0]
    raise ValueError(
        f"agent kind {kind.name}: the plugin packaged as {top_level} provides no agent-kind item {kind.name}"
    )


def register_agent_kind(kind: AgentKind, item: PluginItem) -> None:
    """Register ``kind``, its ``item``'s kind, in the write-target generation.

    Raises ``ValueError`` naming every refusal: the declaration's against itself and its item, and
    a name another registration already holds.
    """
    shipped = {item.connector.id} if item.connector is not None else set[str]()
    refusals = kind_registration_refusals(
        kind, shipped_connectors=shipped, item_signin_fallback_setting=item.signin_fallback_setting
    )
    target = _GENERATION.write_target()
    if kind.name in target:
        refusals.append(f"agent kind {kind.name} is already registered")
    if refusals:
        raise ValueError("; ".join(refusals))
    target[kind.name] = InstalledKind(kind=kind, description=item.description)


def installed_kind(name: str) -> InstalledKind | None:
    """The committed kind ``name``, or ``None`` where no installed item registers it."""
    return _GENERATION.committed().get(name)


def kind_reads_images(name: str) -> bool:
    """Whether the committed kind ``name`` reads images; a kind no installed item registers reads none."""
    installed = installed_kind(name)
    return installed is not None and installed.kind.capabilities.images


def kind_takes_custom_image(name: str) -> bool:
    """Whether the committed kind ``name`` runs a template's own image; a kind no installed item registers runs none."""
    installed = installed_kind(name)
    return installed is not None and installed.kind.capabilities.custom_image


def installed_kinds() -> list[InstalledKind]:
    """Every committed kind, in name order."""
    return [_GENERATION.committed()[name] for name in sorted(_GENERATION.committed())]


def reset_kind_registry() -> None:
    """Clear the write-target generation before a pass re-imports the manifest's modules."""
    _GENERATION.write_target().clear()


def begin_staging() -> None:
    """Open a fresh staged generation the epoch build registers into."""
    _GENERATION.begin()


def commit_staging() -> None:
    """Promote the staged generation in one reference assignment; a no-op when none is open."""
    _GENERATION.commit()


def abort_staging() -> None:
    """Drop the staged generation on a failed build; a no-op when none is open."""
    _GENERATION.abort()


__all__ = [
    "InstalledKind",
    "abort_staging",
    "begin_staging",
    "commit_staging",
    "installed_kind",
    "installed_kinds",
    "kind_item",
    "kind_reads_images",
    "kind_takes_custom_image",
    "register_agent_kind",
    "reset_kind_registry",
]
