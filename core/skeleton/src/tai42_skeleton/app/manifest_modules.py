"""The modules a manifest names for a registration pass, by kind, in import order."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.app.route_defaults import effective_router_modules

if TYPE_CHECKING:
    from tai42_contract.manifest import Manifest

CORE_SLOT_KINDS = ("backend", "sandbox", "storage", "monitoring")


def manifest_modules_by_kind(manifest: Manifest) -> dict[str, list[str]]:
    """Every module ``manifest`` names for import, by kind, the kinds and each kind's modules in import order.

    The kinds are the additive roles (lifecycle/webhook_verifier/channel/router/middleware/
    extensions/tools/agents) and the scalar slots (``CORE_SLOT_KINDS``); an unset slot names no
    module. ``connectors``, ``mcp`` servers and ``api_tools`` name no import path and are absent.
    """
    slots = {kind: getattr(manifest, f"{kind}_module") for kind in CORE_SLOT_KINDS}
    return {
        "lifecycle": list(manifest.lifecycle_modules or []),
        "webhook_verifier": list(manifest.webhook_verifier_modules or []),
        "channel": list(manifest.channel_modules or []),
        "router": effective_router_modules(manifest),
        "middleware": list(manifest.middlewares_modules or []),
        **{kind: [module] for kind, module in slots.items() if module},
        "extensions": list(manifest.extensions_modules or []),
        "tools": [cfg.module for cfg in manifest.tools],
        "agents": [cfg.module for cfg in manifest.agents],
    }
