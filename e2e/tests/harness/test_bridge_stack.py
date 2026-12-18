"""The bridge stack serves what its suites drive: the api door's message media upload among it."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_e2e.manifests import build_bridge_stack
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import resolve_variants

from ._resources_support import never_booted_resources, with_unserved_medium_stubs

pytestmark = pytest.mark.needs("no-stack")


def test_the_bridge_stack_takes_an_api_door_message_s_media_through_the_media_door(tmp_path: Path) -> None:
    res = with_unserved_medium_stubs(never_booted_resources(storage_root=str(tmp_path)))
    config = build_bridge_stack(
        res, resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))
    )
    assert {"tai42_skeleton.routers.media", "tai42_skeleton.routers.conversations"} <= {
        *config.manifest["routers_modules"]
    }
