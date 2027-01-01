"""The deployment block a host-side ``tai marketplace`` command runs in: the boot read, then the
process app bound onto ``tai42_app`` for the block, as a server binds it."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.cli.native.host_boot import deployment, run_host_command


async def test_the_deployment_block_reads_the_boot_manifest_and_binds_the_process_app_for_the_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    read = object()

    class _Lifecycle:
        async def read_boot_manifest(self) -> Any:
            events.append("boot:read")
            return read

    process_app = SimpleNamespace(lifecycle=_Lifecycle())
    monkeypatch.setattr(instance, "_app", process_app)
    outer = SimpleNamespace(lifecycle=object())

    with tai42_app.bound(outer):
        async with deployment() as manifest:
            assert manifest is read
            assert tai42_app.lifecycle is process_app.lifecycle
        assert tai42_app.lifecycle is outer.lifecycle
    assert events == ["boot:read"]


async def test_the_deployment_block_names_an_absent_config_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    def _absent_provider() -> Any:
        raise ImportError("config mode 'vault' needs the 'tai42_config_vault' provider (install tai42-config-vault)")

    monkeypatch.setattr("tai42_skeleton.app.build.build_app", _absent_provider)

    with pytest.raises(click.ClickException, match="needs the 'tai42_config_vault' provider"):
        async with deployment():
            pytest.fail("the block ran without a process app")


@pytest.mark.parametrize(
    ("text", "refusal"),
    [
        ("default_routers: none\nkey: 's3cr3t-value\n", "is not valid YAML at line 3, column 1"),
        (
            "default_routers: !ENV ${PROBE_VALUE}\n",
            "is not a valid manifest: default_routers: Input should be 'all', 'api' or 'none'",
        ),
    ],
    ids=["unreadable YAML", "refused field"],
)
def test_an_invalid_manifest_ends_a_host_command_with_one_error_naming_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, refusal: str
) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(text)
    monkeypatch.setenv("PROBE_VALUE", "s3cr3t-value")

    async def _command() -> None:
        async with deployment(str(path)):
            pytest.fail("the block ran on an invalid manifest")

    with pytest.raises(click.ClickException) as refused:
        run_host_command(_command())

    assert refused.value.message.startswith(f"the configured manifest at {path} {refusal}")
    assert "\n" not in refused.value.message
    assert "s3cr3t-value" not in refused.value.message
