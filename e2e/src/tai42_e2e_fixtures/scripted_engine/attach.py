"""The exec that attaches to the engine: the script of every case's relay."""

from __future__ import annotations

import asyncio

from tai42_e2e_fixtures.scripted_engine.paths import ENGINE_HOME
from tai42_e2e_fixtures.scripted_engine.relay import run_relay

if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_relay(ENGINE_HOME)))
