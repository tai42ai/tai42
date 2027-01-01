"""Fixture whose import reaches ``every_hook`` first, before that module's own manifest row."""

import importlib

importlib.import_module(".every_hook", __package__)
