"""An engine that comes up, places a credential file, writes down the start it was given and runs no turn."""

from __future__ import annotations

import json

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.left_on_home import leave_credentials
from tai42_e2e_fixtures.scripted_engine.start import start_engine


async def play(engine: ScriptedEngine) -> None:
    leave_credentials(engine.home)
    start = {
        "engine_id": engine.engine_id,
        "options": engine.start.options,
        "remote_control": engine.start.remote_control,
    }
    with (engine.home / "starts").open("a", encoding="utf-8") as starts:
        print(json.dumps(start), file=starts)


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play)))
