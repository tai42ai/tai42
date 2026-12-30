"""Tools an owned record of alice's stands behind: a preset's and a custom connector's, each with one branch."""

from __future__ import annotations

from typing import Any

from tai42_contract.presets import PresetOwnership, PresetSpec

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest

from ..connectors.custom._records import custom_record
from .mounted_deployment import MountedDeployment

PRESET_WITH_BRANCH = Manifest.model_validate(
    {
        "extensions_modules": ["tests.presets._ext_fixtures"],
        "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["vault"]}],
    }
)


async def bind_preset(name: str = "p", **ownership: Any) -> None:
    """Bind alice's preset ``name`` over ``vault``, with its branch ``<name>_exta``."""
    await instance.app.presets.store.create_preset(
        PresetSpec(name=name, description="d", base_tool="vault", fixed_kwargs={}),
        extensions=[["exta"]],
        ownership=PresetOwnership(owner="alice", **ownership),
    )
    await instance.app.preset_manager.reload(name)


RELAY = "relay_0a1b2c3d"
RELAY_TOOLS = ("relay__send", "relay__send_plainwrap")


def serve_relay(deployment: MountedDeployment, **ownership: Any) -> None:
    """Serve alice's custom connector ``relay``, its tool ``send`` with one branch."""
    by_url = {"type": "mcp-url", "definition": {"url": "https://relay.example/mcp"}, "credential": {"kind": "none"}}
    deployment.hold_custom(custom_record(**by_url, **ownership))
    deployment.settings = deployment.settings.model_copy(update={"extensions": {"send": [["plainwrap"]]}})
