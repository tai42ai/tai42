"""Fixture extension that returns the tool it is handed under the name it has: the binder names its branch."""

from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind


@tai42_app.extensions.extension(kind=ExtensionKind.WRAPPER, name="samename")
def samename(func, name, desc):
    return func
