"""One manifest-named module of an import pass."""

from dataclasses import dataclass

from tai42_skeleton.app.importer import is_package_module
from tai42_skeleton.app.mount_map import MountBinding


@dataclass(frozen=True)
class ManifestRow:
    """One manifest-named module of an import pass, with what its drop and its import both read.

    ``route_siblings`` are the route-registering sibling modules dropped and imported again under
    ``binding``; ``left_out`` are the route-carrying item modules of its package, which only their
    own rows import.
    """

    module: str
    kind: str
    binding: MountBinding | None
    route_siblings: frozenset[str]
    left_out: frozenset[str]

    def imports(self, module: str) -> bool:
        """Whether every pass that holds this row drops ``module`` and imports it again."""
        return is_package_module(module, self.module, self.route_siblings, modules_left_out=self.left_out)
