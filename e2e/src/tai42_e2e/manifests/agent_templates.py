"""The agent-template family's stack and the fake agent kinds' manifest rows.

The fake kinds are one plugin of ``agent-kind`` items (``tai42_e2e_kinds``): a stack names an item
by its module in the manifest's ``agents`` section, and the item that ships a connector carries
its installed-connector entry, as an install writes them.
"""

from __future__ import annotations

from dataclasses import replace
from importlib.resources import files
from typing import TYPE_CHECKING

from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.plugins import connector_cardinality
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME, parse_plugin_spec

from tai42_e2e.manifests.auth import build_owned_keys_stack
from tai42_e2e.manifests.core import build_minimal_stack
from tai42_e2e_kinds.names import (
    DOUBLED_KIND_MODULE,
    FAKE_KIND_MODULE,
    SIGNIN_KIND,
    SIGNIN_KIND_MODULE,
    UNSHIPPED_KIND_MODULE,
)

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig, StackResources
    from tai42_e2e.variants import Variants

#: The ceiling a template's ``network`` is checked against on the template family's stack.
TEMPLATES_NETWORK_CEILING = "internal"

#: The deployment default tools the template family's stack sets.
TEMPLATES_DEFAULT_TOOLS = '["docs_*"]'


def agent_kind_row(module: str) -> dict[str, str]:
    """The ``agents`` row that loads the fake kind item ``module`` names."""
    return {"title": module, "module": module}


def signin_kind_connector() -> InstalledConnector:
    """The installed-connector entry of the fake kind with a connector, read off its plugin spec."""
    spec = parse_plugin_spec(files("tai42_e2e_kinds").joinpath(PLUGIN_SPEC_FILENAME).read_text(encoding="utf-8"))
    (item,) = [item for item in spec.provides if item.name == SIGNIN_KIND]
    if item.connector is None:
        raise AssertionError(f"the fake kind {SIGNIN_KIND} ships no connector")
    return InstalledConnector(
        item=item.name,
        cardinality=connector_cardinality(item.kind),
        display_name=item.name,
        description=item.description,
        connector=item.connector,
    )


def with_fake_kinds(manifest: dict) -> dict:
    """``manifest`` with the fake kind and the fake kind with a connector installed beside its own rows."""
    return {
        **manifest,
        "agents": [
            *manifest.get("agents", []),
            agent_kind_row(FAKE_KIND_MODULE),
            agent_kind_row(SIGNIN_KIND_MODULE),
        ],
        "connectors": [
            *manifest.get("connectors", []),
            signin_kind_connector().model_dump(mode="json", exclude_none=True),
        ],
    }


def build_agent_templates_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The owned-keys stack with the agents family mounted and the two fake kinds installed.

    Access control is on, so a template is its creator's and a key acts as its own principal. The
    network ceiling is ``TEMPLATES_NETWORK_CEILING`` and the deployment default tools
    ``TEMPLATES_DEFAULT_TOOLS``. Seeded with a root key (``seed_auth=True``)."""
    base = build_owned_keys_stack(res, variants)
    manifest = with_fake_kinds(
        {**base.manifest, "routers_modules": [*base.manifest["routers_modules"], "tai42_skeleton.routers.agents"]}
    )
    env = {
        **base.env,
        "TAI_MCP_SANDBOX_EGRESS": TEMPLATES_NETWORK_CEILING,
        "TAI_AGENTS_DEFAULT_TOOLS": TEMPLATES_DEFAULT_TOOLS,
    }
    return replace(base, name="agent-templates", manifest=manifest, env=env)


def build_fake_kinds_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The minimal stack with the agents family mounted and the two fake kinds installed: their listing's home."""
    base = build_minimal_stack(res, variants)
    manifest = with_fake_kinds(
        {**base.manifest, "routers_modules": [*base.manifest["routers_modules"], "tai42_skeleton.routers.agents"]}
    )
    return replace(base, name="fake-kinds", manifest=manifest)


def _refused_kind_stack(res: StackResources, variants: Variants, *, name: str, module: str) -> StackConfig:
    base = build_minimal_stack(res, variants)
    manifest = {**base.manifest, "agents": [*base.manifest.get("agents", []), agent_kind_row(module)]}
    return replace(base, name=name, manifest=manifest)


def build_doubled_kind_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The minimal stack loading the fake kind that names its sign-in fall-back among its credential settings."""
    return _refused_kind_stack(res, variants, name="doubled-kind", module=DOUBLED_KIND_MODULE)


def build_unshipped_kind_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The minimal stack loading the fake kind that names a connector its item does not ship."""
    return _refused_kind_stack(res, variants, name="unshipped-kind", module=UNSHIPPED_KIND_MODULE)


__all__ = [
    "TEMPLATES_DEFAULT_TOOLS",
    "TEMPLATES_NETWORK_CEILING",
    "agent_kind_row",
    "build_agent_templates_stack",
    "build_doubled_kind_stack",
    "build_fake_kinds_stack",
    "build_unshipped_kind_stack",
    "signin_kind_connector",
    "with_fake_kinds",
]
