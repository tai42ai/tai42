"""The ``claude_code`` engine's own code, importable as the package ``engine``, the name it runs under in a session.

Importing it by its installed name would run the kind's own package, which needs a bound app. This module makes the
installed engine code importable under that name once, and hands a test the engine's modules it reads.
"""

from __future__ import annotations

import sys
from importlib.machinery import ModuleSpec
from importlib.util import find_spec, module_from_spec
from pathlib import Path


def _reach_engine_code() -> None:
    installed = find_spec("tai42_agents")
    if installed is None or not installed.submodule_search_locations:
        raise ModuleNotFoundError("tai42-agents is not installed: the engine's code is not there to import")
    package = ModuleSpec("engine", None, is_package=True)
    package.submodule_search_locations = [
        str(Path(location, "claude_code", "engine")) for location in installed.submodule_search_locations
    ]
    sys.modules["engine"] = module_from_spec(package)


# Before the imports below, which import from ``engine``.
if "engine" not in sys.modules:
    _reach_engine_code()

from engine import (  # noqa: E402 - the name ``engine`` exists once the lines above ran
    bridge_names,
    codec,
    commands,
    conversation_end,
    conversation_files,
    copy_store,
    credentials,
    error_codes,
    life,
    placed_values,
    protocol,
    redaction,
    rewind_record,
    transcript,
    turn_point,
    turns_ledger,
)

__all__ = [
    "bridge_names",
    "codec",
    "commands",
    "conversation_end",
    "conversation_files",
    "copy_store",
    "credentials",
    "error_codes",
    "life",
    "placed_values",
    "protocol",
    "redaction",
    "rewind_record",
    "transcript",
    "turn_point",
    "turns_ledger",
]
