"""The manifest leaf: registers nothing itself, importing the route sibling for its registrations."""

import importlib

importlib.import_module("door_route_sibling_plugin.inbound")
