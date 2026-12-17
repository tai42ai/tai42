"""The connection acts' module stands on its own: a program that imports it first gets it whole."""

from __future__ import annotations

import subprocess
import sys


def test_the_connection_acts_import_first_in_a_fresh_interpreter() -> None:
    done = subprocess.run(
        [sys.executable, "-c", "import tai42_e2e.connections"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
