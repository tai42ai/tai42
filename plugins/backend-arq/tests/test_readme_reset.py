"""The README's command that resets the schedule store deletes each stored key whole, and no other stack's."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from tai42_backend_arq.settings import ArqSettings

_README = Path(__file__).resolve().parents[1] / "README.md"

# Lists the stored keys a scan's pattern matches, one per line, and records each key a delete is given.
_REDIS_CLI = """#!/bin/sh
if [ "$1 $2" = "--scan --pattern" ]; then
    while IFS= read -r key; do
        case "$key" in $3) printf '%s\\n' "$key" ;; esac
    done < "$STORED"
else
    shift
    printf '%s\\n' "$@" >> "$DELETED"
fi
"""


def _reset_command() -> str:
    """The one shell block of the README that scans for the stored schedules."""
    blocks = re.findall(r"^```bash\n(.*?)^```$", _README.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    [command] = [block for block in blocks if "redis-cli --scan" in block]
    return command


@pytest.mark.parametrize("env", [{}, {"ARQ_QUEUE_NAME": "stack-a"}], ids=["default-queue", "named-queue"])
def test_reset_deletes_every_schedule_of_the_stack_and_none_of_another(tmp_path: Path, env: dict[str, str]) -> None:
    settings = ArqSettings(queue_name=env["ARQ_QUEUE_NAME"]) if env else ArqSettings()
    keys = [settings.arq_schedule_key(name) for name in ("nightly", "daily digest", 'the "late" one')]
    theirs = ArqSettings(queue_name="stack-b").arq_schedule_key("nightly")
    stored, deleted = tmp_path / "stored", tmp_path / "deleted"
    stored.write_text("".join(f"{key}\n" for key in [theirs, *keys]), encoding="utf-8")
    redis_cli = tmp_path / "bin" / "redis-cli"
    redis_cli.parent.mkdir()
    redis_cli.write_text(_REDIS_CLI, encoding="utf-8")
    redis_cli.chmod(0o755)

    subprocess.run(
        ["bash", "-c", _reset_command()],
        env={
            "PATH": f"{redis_cli.parent}{os.pathsep}{os.environ['PATH']}",
            "STORED": str(stored),
            "DELETED": str(deleted),
            **env,
        },
        check=True,
        timeout=60,
    )

    assert deleted.read_text(encoding="utf-8").splitlines() == keys
