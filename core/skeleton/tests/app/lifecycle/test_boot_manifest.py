"""The live-manifest MCP re-read graft, and what the boot manifest read leaves alone."""

from __future__ import annotations

import asyncio

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from ._doubles import _cfg


def test_refresh_manifest_mcp_grafts_reread_rows(monkeypatch):
    async def run():
        async with app.app_context(Manifest.model_validate({})):
            fresh = Manifest.model_validate({"mcp": [_cfg("late").model_dump()]})
            monkeypatch.setattr(app.config.config_manager, "read_manifest", lambda: fresh.model_dump())
            app._refresh_manifest_mcp()
            assert app._manifest is not None
            assert "late" in (app._manifest.mcp_map or {})

    asyncio.run(run())


def test_the_boot_manifest_read_alone_leaves_the_ready_file(monkeypatch, tmp_path):
    # Host-side commands read the boot manifest beside a live worker, which writes its file only once.
    ready_file = tmp_path / "ready"
    ready_file.write_text("ready\n")
    monkeypatch.setenv("TAI_READY_SENTINEL_PATH", str(ready_file))
    monkeypatch.setattr(app.config.config_manager, "read_env", dict)
    monkeypatch.setattr(app.config.config_manager, "read_manifest", dict)

    monkeypatch.setattr(app, "_bus", None)

    asyncio.run(app.lifecycle.read_boot_manifest())
    assert ready_file.read_text() == "ready\n"
