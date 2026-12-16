"""The jq library files the suite installs into a stack, and the door that installs them.

The jq library is the set of ``.jq`` files whose defs every jq program of a stack may call
by name. ``PUT /api/jq-library/files`` makes the sent set the library files as a whole, so a
stack installs :data:`SUITE_JQ_LIBRARY` once and a test that changes the library sends the
suite's files beside its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_e2e.httpapi import ApiClient

# Library file path (relative to the library) -> its text. Every def is ``e2e_``-prefixed:
# a def name is global across the library files and the state templates' jq files.
SUITE_JQ_LIBRARY: Mapping[str, str] = {
    "text/words.jq": 'def e2e_shout: ascii_upcase + "!";\n',
    "events/levels.jq": "def e2e_level_at_least($floor): .level >= $floor;\ndef e2e_raised: e2e_level_at_least(3);\n",
}


async def put_jq_library(api: ApiClient, files: Mapping[str, str]) -> dict[str, Any]:
    """Make ``files`` the stack's jq library files; returns the door's ``written`` /
    ``deleted`` / ``kept`` answer."""
    return await api.put("/api/jq-library/files", json={"files": dict(files)})
