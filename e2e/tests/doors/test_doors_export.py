"""``tai doors export`` prints the door registry as the core and every installed plugin declare it, with no server.

The real ``tai`` console script runs as a subprocess in the suite's own environment, where every
first-party plugin is installed, from a clean environment and a neutral working directory: no
stack is booted, no manifest is read. The printed registry holds every core door, each
first-party channel plugin's ``channel:<name>`` door and each first-party plugin's own doors, and
no door whose operation the platform does not serve.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tai42_e2e.binaries import tai_bin

from ._doors_support import CORE_DOORS, FIRST_PARTY_CHANNELS, FIRST_PARTY_PLUGIN_DOORS, UNSERVED_DOORS, channel_door

pytestmark = [pytest.mark.backendless, pytest.mark.needs("cli", "no-stack")]


def test_export_reads_every_core_and_first_party_plugin_door(tmp_path: Path) -> None:
    env = {
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"]),
        "HOME": os.environ.get("HOME", str(tmp_path)),
    }
    result = subprocess.run(
        [tai_bin(), "doors", "export"], env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, f"exit {result.returncode}; stderr:\n{result.stderr}\nstdout:\n{result.stdout}"

    names = {row["name"] for row in json.loads(result.stdout)["doors"]}
    expected = CORE_DOORS | FIRST_PARTY_PLUGIN_DOORS | {channel_door(name) for name in FIRST_PARTY_CHANNELS}
    assert expected <= names, sorted(expected - names)
    assert not UNSERVED_DOORS & names, sorted(UNSERVED_DOORS & names)
