"""The bridge stack serves what its suites drive: the api door's message media upload among it."""

from __future__ import annotations

from dataclasses import fields, replace
from pathlib import Path

import pytest

from tai42_e2e import StackResources
from tai42_e2e.manifests import build_bridge_stack
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import resolve_variants

pytestmark = pytest.mark.needs("no-stack")


def test_the_bridge_stack_takes_an_api_door_message_s_media_through_the_media_door(tmp_path: Path) -> None:
    res = StackResources(
        redis_idx=1,
        redis_url="redis://127.0.0.1:6379/1",
        probe_redis_url="redis://127.0.0.1:6379/0",
        pg_host="127.0.0.1",
        pg_port=5432,
        pg_user="postgres",
        pg_password="postgres",
        pg_db="tai42_e2e_probe",
        storage_root=str(tmp_path),
    )
    # Every mock medium's recording stub, at an address nothing listens on: the stack is built, never booted.
    stubs = {
        f.name: "http://127.0.0.1:1" for f in fields(StackResources) if f.name.endswith(("_stub_base", "_api_base_url"))
    }
    config = build_bridge_stack(
        replace(res, **stubs), resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))
    )
    assert {"tai42_skeleton.routers.media", "tai42_skeleton.routers.conversations"} <= {
        *config.manifest["routers_modules"]
    }
