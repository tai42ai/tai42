"""Reading a backup section's payload: its format version and its timestamps.

A section payload carries an integer ``version`` naming its format. A section reads every
version from 1 up to the one it writes; a payload without a usable version, or of a newer
format, is refused before any write.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any


class BackupPayloadVersionError(ValueError):
    """A backup-section payload whose version this build does not read; nothing is written."""


def read_payload_version(payload: Mapping[str, Any], *, supported: int, section: str) -> int:
    """The payload's format version, refused unless it is an integer from 1 to ``supported``.

    A bool is refused explicitly: it is an ``int`` subclass, so ``true`` would read as 1.
    """
    version = payload.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise BackupPayloadVersionError(f"the {section} backup payload carries no valid version (got {version!r})")
    if version > supported:
        raise BackupPayloadVersionError(
            f"the {section} backup payload version {version} is newer than this build supports ({supported})"
        )
    return version


def payload_timestamp(value: str | None) -> datetime:
    """A payload timestamp (an ISO-8601 string) as a ``datetime``; a missing one is now.

    A missing value takes the current time rather than ``None``, so a restore writing a NOT
    NULL column gets a real value. An exporter always emits one; a missing value comes only
    from a hand-edited or foreign payload.
    """
    if value is None:
        return datetime.now(tz=UTC)
    return datetime.fromisoformat(value)


__all__ = [
    "BackupPayloadVersionError",
    "payload_timestamp",
    "read_payload_version",
]
