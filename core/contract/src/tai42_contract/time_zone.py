"""The one validator for the time zone a message is sent with: a key of the IANA time zone database.

A zone on a message is that of the people it is sent to, read by a surface that does not know the
person's own. ``None`` means none was given, never a default zone; a present key must be one the database
lists, or the boundary rejects it loudly.
"""

from __future__ import annotations

from functools import cache
from importlib.resources import files


class InvalidTimeZoneError(ValueError):
    """A supplied time zone is not a key of the IANA time zone database."""


@cache
def _iana_time_zones() -> frozenset[str]:
    """The names the database lists, the same on every machine.

    A system's own zone folder also holds files that are no zone, such as ``localtime``. ``Factory`` is
    the database's entry for a clock whose zone was never set.
    """
    listed = files("tzdata").joinpath("zones").read_text(encoding="utf-8").split()
    return frozenset(listed) - {"Factory"}


def canonical_time_zone(key: str) -> str:
    """Return ``key`` as the database spells it, or raise :class:`InvalidTimeZoneError`.

    Surrounding whitespace is dropped.
    """
    name = key.strip()
    if name not in _iana_time_zones():
        raise InvalidTimeZoneError(f"{key!r} is not an IANA time zone, such as 'Europe/Paris'")
    return name


def normalize_optional_time_zone(key: str | None) -> str | None:
    """Validate ``key`` when present; pass ``None`` through unchanged."""
    return None if key is None else canonical_time_zone(key)
