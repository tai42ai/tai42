"""The capability-free test process, read from its own capability sets as the kernel reports them."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tai42_kit.capability_testing import argv_without_capabilities
from tai42_kit.time_testing import WAIT_TIMEOUT_S

_STATUS_FIELDS = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb", "NoNewPrivs")
_PRINT_STATUS = "import sys; sys.stdout.write(open('/proc/self/status').read())"


def _status_of(text: str) -> dict[str, int]:
    fields = dict(line.split(":\t", 1) for line in text.splitlines() if ":\t" in line)
    return {name: int(fields[name].strip(), 16) for name in _STATUS_FIELDS}


def test_the_process_holds_no_capability_and_can_gain_none() -> None:
    own = _status_of(Path("/proc/self/status").read_text())

    reported = subprocess.run(
        argv_without_capabilities([sys.executable, "-c", _PRINT_STATUS]),
        capture_output=True,
        text=True,
        timeout=WAIT_TIMEOUT_S,
        check=True,
    )

    assert _status_of(reported.stdout) == {
        "CapInh": 0,
        "CapPrm": 0,
        "CapEff": 0,
        "CapBnd": 0 if os.geteuid() == 0 else own["CapBnd"],
        "CapAmb": 0,
        "NoNewPrivs": 1,
    }


def test_a_host_without_setpriv_raises_naming_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(FileNotFoundError, match=r"^setpriv is not on this host: "):
        argv_without_capabilities(["true"])
