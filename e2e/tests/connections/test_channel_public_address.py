"""A channel plugin reads the deployment's public address at startup and refuses to start without it.

The fake channel plugin of the fixtures (``tai42_e2e_fixtures.stub_channel``) reads the address
through the platform's ``tai42_app.http.public_base_url()`` door in a startup hook. Loaded on the
connectors stack, the stack refuses to boot while ``TAI_PUBLIC_BASE_URL`` is empty — the settings
layer reads an empty value as unset — and the boot failure carries the plugin's named error; with
the address set, the stack boots and the fixture channel is registered.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace

import pytest
from tai42_kit.settings import not_configured_message

from tai42_e2e.manifests import PUBLIC_BASE_URL, build_connections_stack
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import StackConfig, StackResources
from tai42_e2e.variants import Variants

# The deliver-only channel the fixture registers (``tai42_e2e_fixtures.stub_channel``).
_STUB_CHANNEL = "stub"
_PUBLIC_BASE_URL_SETTING = "TAI_PUBLIC_BASE_URL"


def _build_stub_channel_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The connections stack with the fixture channel loaded and the channel catalog door mounted."""
    config = build_connections_stack(res, variants)
    manifest = {
        **config.manifest,
        "channel_modules": ["tai42_e2e_fixtures.stub_channel"],
        "routers_modules": [*config.manifest["routers_modules"], "tai42_skeleton.routers.channels"],
    }
    return replace(config, manifest=manifest)


@pytest.mark.needs("no-stack", "process", "setting:TAI_PUBLIC_BASE_URL")
async def test_empty_public_base_url_aborts_boot(fresh_stack: Callable[..., TaiStack]) -> None:
    refusal = not_configured_message(f"the {_STUB_CHANNEL} channel", _PUBLIC_BASE_URL_SETTING)
    with pytest.raises(RuntimeError, match=re.escape(refusal)):
        fresh_stack(_build_stub_channel_stack, env_overrides={_PUBLIC_BASE_URL_SETTING: ""})


@pytest.mark.needs("process", "setting:TAI_PUBLIC_BASE_URL", "setting:tai42_e2e_fixtures.stub_channel")
async def test_set_public_base_url_boots_with_the_channel_registered(fresh_stack: Callable[..., TaiStack]) -> None:
    stack = fresh_stack(_build_stub_channel_stack, env_overrides={_PUBLIC_BASE_URL_SETTING: PUBLIC_BASE_URL})

    listing = await stack.api(port=stack.port_a).get("/api/channels")

    assert _STUB_CHANNEL in [channel["name"] for channel in listing["channels"]], listing
