"""The installer's plugin-migration step: ``tai db migrate`` in a process of its own, run
AFTER the package lands and BEFORE the manifest patch activates it.

The collaborators are the installer harness's fakes and the child is real: a script named
``tai`` stands beside the interpreter the installer reads, in place of the console script, so
the tests pin what the child is started with, when it runs, what becomes of its output, and
the no-partial-state guarantee when it fails or the operation is cancelled.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from tai42_kit.process_existence import process_group_exists
from tai42_kit.time_testing import poll_until
from tests._deployment_env import recapture_deployment_env

from tai42_skeleton.marketplace import installer_base as installer_base_module
from tai42_skeleton.marketplace import unwind
from tai42_skeleton.marketplace.environments.layout import layer_dir
from tai42_skeleton.marketplace.errors import PluginMigrationError
from tai42_skeleton.operations._marketplace_errors import to_operation_error

from ._installer_fakes import Harness, layer_inputs
from ._specs import make_resolved, make_spec, mcp_server_item, spec_with_migrations


@pytest.fixture(autouse=True)
def _versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")


def _put_tai(monkeypatch: pytest.MonkeyPatch, h: Harness, bin_dir: Path, body: str) -> None:
    """Put a ``tai`` running the shell text ``body`` beside the interpreter; its start is the event ``migrate``."""
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "tai"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))
    run_process = installer_base_module.run_process

    async def recorded(argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> tuple[int | None, str]:
        h.events.append("migrate")
        return await run_process(argv, env=env)

    monkeypatch.setattr(installer_base_module, "run_process", recorded)


def _steps(h: Harness) -> list[str]:
    return [event for event in h.events if event in ("pip", "migrate", "store:record", "cm:write")]


async def test_install_runs_the_migrate_after_the_swap_and_before_the_manifest_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    h = Harness()
    h.registry.resolved = make_resolved(spec_with_migrations(), version="1.0.0")
    assert h.plugins_dir is not None
    current = layer_dir(h.plugins_dir).current
    ran = tmp_path / "ran"
    _put_tai(monkeypatch, h, tmp_path / "bin", f'{{ echo "$0 $*"; readlink "{current}"; }} > "{ran}"')

    await h.installer().install("tai42/acct")

    # The child saw the new build as the layer's current one.
    assert ran.read_text().splitlines() == [f"{tmp_path / 'bin' / 'tai'} db migrate", str(current.readlink())]
    assert _steps(h) == ["pip", "migrate", "store:record", "cm:write"]


async def test_the_migrate_starts_with_the_deployment_env_and_not_the_process_s(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MIGRATE_CHILD_TEST_DEPLOYED", "deployed")
    recapture_deployment_env()
    # What an applied stored setting does to the serving process.
    monkeypatch.setenv("MIGRATE_CHILD_TEST_DEPLOYED", "changed since")
    monkeypatch.setenv("MIGRATE_CHILD_TEST_STORED", "stored")
    h = Harness()
    h.registry.resolved = make_resolved(spec_with_migrations(), version="1.0.0")
    seen = tmp_path / "env"
    _put_tai(monkeypatch, h, tmp_path / "bin", f'env > "{seen}"')

    await h.installer().install("tai42/acct")

    lines = [line for line in seen.read_text().splitlines() if line.startswith("MIGRATE_CHILD_TEST_")]
    assert lines == ["MIGRATE_CHILD_TEST_DEPLOYED=deployed"]


async def test_the_migrate_s_output_is_logged_and_the_plugin_is_not_imported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    h = Harness()
    h.registry.resolved = make_resolved(spec_with_migrations(), version="1.0.0")
    h.pip.layer_files = {"tai42-acct": {"1.0.0": {"tai42_acct/__init__.py": "raise RuntimeError('imported')\n"}}}
    output = "converted 3 rows\nApplied tai42-acct 0001_baseline.\nApplied 1 migration(s)."
    _put_tai(monkeypatch, h, tmp_path / "bin", f"cat <<'END'\n{output}\nEND")

    with caplog.at_level(logging.INFO, logger=installer_base_module.__name__):
        await h.installer().install("tai42/acct")

    assert output in caplog.text
    assert "tai42_acct" not in sys.modules


async def test_plugin_without_migrations_starts_no_child(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    h = Harness()
    h.registry.resolved = make_resolved(make_spec(), version="1.0.0")
    _put_tai(monkeypatch, h, tmp_path / "bin", "exit 1")

    await h.installer().install("tai42/toolbox")

    assert _steps(h) == ["pip", "store:record", "cm:write"]


_REFUSAL = (
    "Error: component 'tai42-acct' version 1 ('baseline') was applied with checksum abc but is now def; "
    "the chain has been rewritten"
)


async def test_a_failed_migrate_swaps_the_build_back_and_reaches_the_operator_with_its_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    h = Harness()
    h.registry.resolved = make_resolved(make_spec(), version="1.0.0")
    await h.installer().install("tai42/toolbox")
    before = layer_inputs(h)
    h.registry.resolved = make_resolved(spec_with_migrations(), version="1.0.0")
    _put_tai(monkeypatch, h, tmp_path / "bin", f"cat >&2 <<'END'\n{_REFUSAL}\nEND\nexit 1")
    h.events.clear()

    with pytest.raises(PluginMigrationError) as caught:
        await h.installer().install("tai42/acct")

    # No half-active plugin: no manifest write, no row, the previous build current with no second pip call.
    assert _steps(h) == ["pip", "migrate"]
    assert list(h.store.rows) == ["tai42/toolbox"]
    assert layer_inputs(h) == before
    assert caught.value.__cause__ is None
    assert to_operation_error(caught.value).message == (
        f"tai42/acct: its schema migrations could not be applied: {_REFUSAL}\n"
        "the previous plugin environment was restored"
    )


async def test_a_cancelled_install_kills_the_migrate_before_it_swaps_the_build_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    h = Harness()
    h.registry.resolved = make_resolved(spec_with_migrations(), version="1.0.0")
    started = tmp_path / "started"
    # The child leads its process group, so its pid is the group's; ``mv`` shows the file only once written.
    _put_tai(
        monkeypatch,
        h,
        tmp_path / "bin",
        f'echo $$ > "{started}.tmp"; mv "{started}.tmp" "{started}"; exec sleep 3600',
    )
    at_the_unwind: list[tuple[bool, list[str] | None]] = []
    unwind_operation = unwind.unwind_operation

    async def recorded(*args: Any, **kwargs: Any) -> str | None:
        at_the_unwind.append((process_group_exists(int(started.read_text())), layer_inputs(h)))
        return await unwind_operation(*args, **kwargs)

    monkeypatch.setattr(unwind, "unwind_operation", recorded)

    task = asyncio.ensure_future(h.installer().install("tai42/acct"))
    await poll_until(started.exists)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    # The child was gone while the new build was still current; then the build was swapped back.
    assert at_the_unwind == [(False, ["tai42/acct 1.0.0"])]
    assert layer_inputs(h) is None
    assert _steps(h) == ["pip", "migrate"]


async def test_update_runs_the_migrate_before_the_manifest_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    h = Harness()
    h.store.preload(make_spec(name="acct", package="tai42-acct", version="1.0.0"), version="1.0.0")
    h.registry.resolved = make_resolved(spec_with_migrations(version="2.0.0"), version="2.0.0")
    _put_tai(monkeypatch, h, tmp_path / "bin", "exit 0")

    await h.installer().update("tai42/acct")

    assert [step for step in _steps(h) if step != "store:record"] == ["pip", "migrate", "cm:write"]


async def test_a_server_package_install_runs_the_migrate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    h = Harness()
    spec = make_spec(name="srvchain", package="tai42-srvchain", provides=[mcp_server_item()], contract=None).model_copy(
        update={"migrations": "migrations"}
    )
    h.registry.resolved = make_resolved(spec, version="1.0.0", contract_range=None)
    h.pip.console_scripts["tai42-srvchain"] = ["srv-mcp"]
    _put_tai(monkeypatch, h, tmp_path / "bin", "exit 0")

    await h.installer().install("tai42/srvchain")

    assert _steps(h) == ["pip", "migrate", "store:record", "cm:write"]
