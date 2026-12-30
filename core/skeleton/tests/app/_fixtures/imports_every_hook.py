"""Fixture whose import reaches ``every_hook`` first, before that module's own manifest row."""

from . import every_hook  # noqa: F401 imported for its registrations
