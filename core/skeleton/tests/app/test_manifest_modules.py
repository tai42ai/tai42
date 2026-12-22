"""The manifest's import modules by kind, in import order."""

from __future__ import annotations

from tai42_contract.manifest import Manifest

from tai42_skeleton.app.manifest_modules import manifest_modules_by_kind
from tai42_skeleton.app.route_defaults import CORE_API_ROUTERS


def test_every_kind_lists_its_modules_in_import_order() -> None:
    manifest = Manifest.model_validate(
        {
            "default_routers": "none",
            "lifecycle_modules": ["acme.lifecycle"],
            "webhook_verifier_modules": ["acme.verifier"],
            "channel_modules": ["acme.channel"],
            "routers_modules": ["acme.routes"],
            "middlewares_modules": ["acme.middleware"],
            "backend_module": "acme.backend",
            "monitoring_module": "acme.monitoring",
            "extensions_modules": ["acme.extensions"],
            "tools": [{"title": "utilities", "module": "acme.tools"}],
            "agents": [{"title": "assistant", "module": "acme.agents"}],
        }
    )

    by_kind = manifest_modules_by_kind(manifest)

    assert list(by_kind) == [
        "lifecycle",
        "webhook_verifier",
        "channel",
        "router",
        "middleware",
        "backend",
        "monitoring",
        "extensions",
        "tools",
        "agents",
    ]
    assert by_kind["router"] == [*CORE_API_ROUTERS, "acme.routes"]
    assert by_kind["lifecycle"] == ["acme.lifecycle"]
    assert by_kind["backend"] == ["acme.backend"]
    assert by_kind["tools"] == ["acme.tools"]
    assert by_kind["agents"] == ["acme.agents"]


def test_an_unset_slot_names_no_module() -> None:
    by_kind = manifest_modules_by_kind(Manifest.model_validate({"default_routers": "none"}))

    assert not {"backend", "sandbox", "storage", "monitoring"} & set(by_kind)
    assert by_kind["channel"] == []
