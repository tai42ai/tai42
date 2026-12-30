"""The jq library files a stack's callers keep, and the door that writes them.

The jq library is the set of ``.jq`` files whose defs a jq program may call by name, each file its owner's.
``PUT /api/jq-library/files`` makes the sent set the caller's own files as a whole and leaves every other owner's
alone, so a test that changes one file sends the caller's other files beside it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_e2e.httpapi import ApiClient

#: The door that lists the files in the caller's reach and replaces the caller's own.
JQ_LIBRARY_FILES_PATH = "/api/jq-library/files"

# Library file path (relative to the library) -> its text. Every def is ``e2e_``-prefixed:
# a def name is global across the library files and the state templates' jq files.
SUITE_JQ_LIBRARY: Mapping[str, str] = {
    "text/words.jq": 'def e2e_shout: ascii_upcase + "!";\n',
    "events/levels.jq": "def e2e_level_at_least($floor): .level >= $floor;\ndef e2e_raised: e2e_level_at_least(3);\n",
}


async def put_jq_library(api: ApiClient, files: Mapping[str, str]) -> dict[str, Any]:
    """Make ``files`` the whole set of the caller's jq library files; returns the door's ``written`` /
    ``deleted`` / ``kept`` answer."""
    return await api.put(JQ_LIBRARY_FILES_PATH, json={"files": dict(files)})


async def jq_library_files(api: ApiClient) -> dict[str, dict[str, Any]]:
    """The files in the caller's reach by key, each the row the list serves."""
    return {row["key"]: row for row in await api.get(JQ_LIBRARY_FILES_PATH)}


async def own_jq_library(api: ApiClient) -> dict[str, str]:
    """The caller's own files, each text as typed under its key."""
    return {key: row["source"] for key, row in (await jq_library_files(api)).items() if row["source"] is not None}


async def put_jq_library_file(api: ApiClient, key: str, text: str) -> dict[str, Any]:
    """Make ``text`` the caller's file ``key``, every other file of theirs kept; the door's answer."""
    return await put_jq_library(api, {**await own_jq_library(api), key: text})


__all__ = [
    "JQ_LIBRARY_FILES_PATH",
    "SUITE_JQ_LIBRARY",
    "jq_library_files",
    "own_jq_library",
    "put_jq_library",
    "put_jq_library_file",
]
