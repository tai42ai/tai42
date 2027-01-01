"""The process's cached modules as a config build found them, for its discard to put back.

A build drops the cached modules of the config's plugins and imports them again. The generation that
goes on serving when the build is discarded still imports at call time, so it needs its own back.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import ModuleType


@dataclass(frozen=True)
class CachedModules:
    """The modules in ``sys.modules`` at one moment, each with what its parent package held under its name."""

    modules: Mapping[str, ModuleType]
    attributes: Mapping[str, object]

    @classmethod
    def taken(cls) -> CachedModules:
        """The cached modules as they stand now."""
        modules = dict(sys.modules)
        attributes: dict[str, object] = {}
        for name in modules:
            package, _, leaf = name.rpartition(".")
            held = getattr(modules.get(package), "__dict__", {})
            if leaf in held:
                attributes[name] = held[leaf]
        return cls(modules, attributes)

    def put_back(self) -> None:
        """Make each of these modules that was dropped or imported again since the cached one again.

        Its parent package holds under its name what it held then. A module first imported since leaves
        when it lies in a package put back, whose own copy it was not imported into; any other stays.
        """
        replaced = {name: module for name, module in self.modules.items() if sys.modules.get(name) is not module}
        for name in list(sys.modules):
            if name not in self.modules and any(package in replaced for package in _packages_of(name)):
                del sys.modules[name]
        for name, module in replaced.items():
            sys.modules[name] = module
            package, _, leaf = name.rpartition(".")
            if package in self.modules:
                setattr(self.modules[package], leaf, self.attributes.get(name, module))


def _packages_of(name: str) -> Iterator[str]:
    """Each package that holds the module ``name``, the nearest first."""
    while "." in name:
        name = name.rpartition(".")[0]
        yield name
