"""Plugin environment requirements: the env vars a plugin's items need at install.

Derived from a validated :class:`~tai42_contract.plugins.PluginSpec`: an item's
required ``!ENV`` markers. The installer reads :func:`accepts_env` to decide
whether to offer an env-supply step.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.plugins import PluginItem, PluginSpec

from tai42_kit.utils.data.env_markers import EnvMarkerRef, scan_env_marker_refs


@dataclass(frozen=True)
class EnvRequirement:
    """One environment variable an installed plugin item requires.

    ``name`` is the variable name; ``secret`` marks a value the platform masks
    in views and profile snapshots. Secret-ness is what the item DECLARES — a
    setting of its ``settings`` marked ``secret`` — never read from the marker
    grammar, which cannot know whether a value is sensitive.
    """

    name: str
    secret: bool


def item_marker_refs(item: PluginItem) -> list[EnvMarkerRef]:
    """Every ``!ENV`` marker ref an item's server declarations carry, in document order.

    The item's ``mcp`` block, then the servers of its connector's sub-services; an
    item that declares no server contributes none.
    """
    refs: list[EnvMarkerRef] = []
    if item.mcp is not None:
        refs.extend(scan_env_marker_refs(item.mcp.model_dump(exclude_none=True)))
    if item.connector is not None:
        for sub in item.connector.sub_services.values():
            if sub.mcp_server is not None:
                refs.extend(scan_env_marker_refs(sub.mcp_server.model_dump(exclude_none=True)))
    return refs


def required_env(item: PluginItem) -> tuple[EnvRequirement, ...]:
    """The environment variables one item requires to install, in first-seen order.

    Each REQUIRED (no-default) ``!ENV`` marker var of the item's server declarations,
    deduped; ``secret`` where the item declares that setting secret. An account's value
    is never required at install: it is a field of the item's connector, filled at connect.
    """
    secret_keys = {setting.key for setting in item.settings if setting.secret}
    seen: set[str] = set()
    result: list[EnvRequirement] = []
    for ref in item_marker_refs(item):
        if not ref.required or ref.var in seen:
            continue
        seen.add(ref.var)
        result.append(EnvRequirement(name=ref.var, secret=ref.var in secret_keys))
    return tuple(result)


def required_env_for_spec(spec: PluginSpec) -> tuple[EnvRequirement, ...]:
    """The ordered union of every item's :func:`required_env`, keyed by name.

    First-seen order across ``spec.provides`` is preserved; when the same var is
    required by two items with different secret-ness, ``secret=True`` wins (a
    value masked by any requirement stays masked).
    """
    order: list[str] = []
    secret_by_name: dict[str, bool] = {}
    for item in spec.provides:
        for requirement in required_env(item):
            if requirement.name not in secret_by_name:
                order.append(requirement.name)
                secret_by_name[requirement.name] = requirement.secret
            else:
                secret_by_name[requirement.name] = secret_by_name[requirement.name] or requirement.secret
    return tuple(EnvRequirement(name=name, secret=secret_by_name[name]) for name in order)


def accepts_env(spec: PluginSpec) -> bool:
    """Whether the installer offers an env-supply step for this spec.

    True iff any item carries at least one ``!ENV`` marker (required OR defaulted
    — an operator may override even a defaulted marker). This is the installer's
    env-acceptance and routing key.
    """
    return any(item_marker_refs(item) for item in spec.provides)
