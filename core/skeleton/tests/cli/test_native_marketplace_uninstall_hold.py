"""``tai marketplace uninstall --offline`` and the store's hold over a plugin's stored skill files.

The command runs through its real deployment block (the boot read on the process app, over a
manifest file binding a scheduling backend) and the real stored-file delete; the installer runs on
the harness's fakes. The process app never starts, so its template-delete referee registry is the
one a process that never started holds.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner, Result
from tai42_cli import app as app_module
from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.schedule_subject import SCHEDULE_CONTRACT_ARG

from tai42_skeleton.app import instance
from tai42_skeleton.cli.native import marketplace_uninstall
from tai42_skeleton.config.file_manager import FileConfigManager
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.hooks import cache as hooks_cache
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.template.delete_referees import TemplateDeleteRefereeRegistry

from ..app._fixtures import schedule_tools
from ..marketplace._skill_files_world import SkillWorld, skill_spec, skill_world, version_folder

_REF = "tai42/toolbox"
_SCHEDULE_TOOLS = [
    "backend_list_schedules",
    "backend_get_schedule",
    "backend_delete_schedule",
    "backend_export_schedules",
]
_SKILL_FILE = f"{version_folder('1.0.0')}/SKILL.md"
_REFUSAL = "Error: stored files cannot be deleted here: what holds them is read only by a running server\n"


def _serve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: SkillWorld) -> None:
    """Serve ``world``'s harness, holding ``notes`` installed at 1.0.0, to the command's real deployment block."""
    world.h.store.preload(skill_spec(), version="1.0.0")
    monkeypatch.delenv("TAI_BUS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)
    reset_all_settings()
    manifest = {
        "default_routers": "none",
        "extensions_modules": ["tests.app._fixtures.schedule_ext"],
        "tools": [{"title": "sched", "module": "tests.app._fixtures.schedule_tools", "include": _SCHEDULE_TOOLS}],
    }
    (tmp_path / "manifest.yml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    monkeypatch.setattr(instance.app, "_config_manager", FileConfigManager(config_dir_path=str(tmp_path)))
    never_started = TemplateDeleteRefereeRegistry()
    monkeypatch.setattr(instance.app._serving_core, "_template_delete_referee_registry", never_started)
    monkeypatch.setattr(ConfigService, "host_side", lambda: world.h.svc)
    monkeypatch.setattr(marketplace_uninstall, "Installer", lambda **kw: world.h.installer(converge=kw["converge"]))


async def _uninstall_offline() -> Result:
    """Run the command off the test's loop: it runs its own."""
    return await asyncio.to_thread(CliRunner().invoke, app_module.app, ["marketplace", "uninstall", "--offline", _REF])


async def _store_hook(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    manager = InMemoryHooksManager(HooksSettings())
    await manager._store_hook(
        HookParams(
            owner="k",
            name="h",
            topic="events",
            target_kind="tool",
            target_name="demo_report",
            runs_as="k",
            runs_as_fingerprint="fp",
            **fields,
        )
    )
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)


async def test_an_offline_uninstall_of_a_skill_file_a_stored_hook_names_is_refused_with_nothing_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with skill_world(monkeypatch) as world:
        world.stage_installed("1.0.0")
        _serve(monkeypatch, tmp_path, world)
        await _store_hook(monkeypatch, condition=TemplatedText(id=_SKILL_FILE))

        result = await _uninstall_offline()

    assert result.exit_code == 1, result.output
    assert result.output == _REFUSAL
    assert world.stored(version_folder("1.0.0"))
    assert _REF in world.h.store.rows


async def test_an_offline_uninstall_of_a_skill_file_a_stored_schedule_names_is_refused_with_nothing_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        schedule_tools,
        "store",
        {
            "nightly": {
                "args": [],
                "kwargs": {
                    schedule_tools.TOOL_NAME_KEY: "demo_report",
                    SCHEDULE_CONTRACT_ARG: {"start_expr": {"id": _SKILL_FILE}},
                },
                "cadence": {"kind": "interval", "seconds": 60},
                "paused": False,
                "ownership": {"owner": "k", "visibility": "private"},
            }
        },
    )
    with skill_world(monkeypatch) as world:
        world.stage_installed("1.0.0")
        _serve(monkeypatch, tmp_path, world)

        result = await _uninstall_offline()

    assert result.exit_code == 1, result.output
    assert result.output == _REFUSAL
    assert world.stored(version_folder("1.0.0"))
    assert _REF in world.h.store.rows


async def test_an_offline_uninstall_of_a_plugin_with_no_stored_skill_file_uninstalls_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with skill_world(monkeypatch) as world:
        _serve(monkeypatch, tmp_path, world)

        result = await _uninstall_offline()

    assert result.exit_code == 0, result.output
    assert marketplace_uninstall.NEXT_START in result.output
    assert _REF not in world.h.store.rows
