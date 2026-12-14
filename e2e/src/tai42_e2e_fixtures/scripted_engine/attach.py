"""The exec that attaches to the engine: the script of every case's relay."""

from __future__ import annotations

import asyncio
import os
from typing import Final

from tai42_e2e_fixtures.scripted_engine.paths import ENGINE_HOME
from tai42_e2e_fixtures.scripted_engine.relay import run_relay

#: The relay's bound on its own output, in the environment of its exec.
OUTPUT_BOUND_VARIABLE: Final = "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES"

if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_relay(ENGINE_HOME, output_max_bytes=int(os.environ[OUTPUT_BOUND_VARIABLE]))))
