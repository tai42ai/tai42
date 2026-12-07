"""The recordings directory: ``<kind>/<key>.json`` per recorded call, ``misses/<kind>/<key>.json`` per refused one.

Any number of processes share the directory. A file is complete from the moment its name exists and is
never rewritten; of several writers of one key the first to publish wins.
"""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

from tai42_kit.llm.replay._errors import ModelReplayFormatError

_FORMAT_VERSION = 1


class ReplayStore:
    """Reads and writes the files of one recordings directory."""

    def __init__(self, directory: Path) -> None:
        """Serve ``directory``; its folders are created by the first write into each."""
        self._directory = directory

    def read(self, kind: str, key: str) -> Any | None:
        """The recorded response of ``key``, or ``None`` when the call is not recorded."""
        path = self._path(kind, key)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        record = json.loads(text)
        version = record.get("version")
        if version != _FORMAT_VERSION:
            raise ModelReplayFormatError(
                f"the recording {path} has format version {version!r}; this release reads version {_FORMAT_VERSION}"
            )
        return record["response"]

    def publish(self, key: str, projection: Mapping[str, Any], response: Any) -> Any:
        """Record ``response`` and return the response on disk: another writer's when it published first."""
        kind = projection["kind"]
        _write_once(
            self._path(kind, key),
            {
                "version": _FORMAT_VERSION,
                "kind": kind,
                "model": projection["model"],
                "key": key,
                "request": projection,
                "response": response,
            },
        )
        return self.read(kind, key)

    def write_miss(self, key: str, projection: Mapping[str, Any]) -> Path:
        """Write the request of an unrecorded call for its reader to compare, and return the file."""
        path = self._directory / "misses" / projection["kind"] / f"{key}.json"
        _write_once(path, projection)
        return path

    def _path(self, kind: str, key: str) -> Path:
        return self._directory / kind / f"{key}.json"


def _write_once(path: Path, document: Mapping[str, Any]) -> None:
    """Create ``path`` whole, or leave the file already there."""
    text = json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Opened by name, not through ``tempfile``, whose files only their owner can read: the directory's
    # processes may run as different users.
    temporary = path.with_name(f"{uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        # A link, unlike a rename, refuses an existing name.
        try:
            os.link(temporary, path)
        except FileExistsError:
            return
    finally:
        temporary.unlink(missing_ok=True)
