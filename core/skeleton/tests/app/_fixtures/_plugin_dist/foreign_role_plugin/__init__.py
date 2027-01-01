"""A fixture distribution with a non-route item and a router item in one package.

A manifest may list this ROOT package under a non-route role (a lifecycle/identity
entry). Importing the package runs its ``provider`` side-effect; its router item's
module ``routes`` captures its mount base at import, so only its own router entry,
under its binding, may import it.
"""

import importlib

importlib.import_module("foreign_role_plugin.provider")
