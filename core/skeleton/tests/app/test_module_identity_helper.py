"""What the restore of the platform's own modules leaves of a dropped module and of its package."""

from __future__ import annotations

import sys

from tai42_skeleton import routers
from tai42_skeleton.app.importer import drop_package_modules
from tai42_skeleton.routers import interactions

from .._module_identity import preserved_own_modules


def test_a_dropped_module_of_the_platform_is_the_one_found_again() -> None:
    names = (interactions.__name__, f"{interactions.__name__}.callback")
    found = [sys.modules[name] for name in names]
    on_package = interactions.__name__.rpartition(".")[2]
    member = getattr(routers, on_package)
    with preserved_own_modules():
        drop_package_modules(interactions.__name__)
        delattr(routers, on_package)
        assert not sys.modules.keys() & set(names)
    assert [sys.modules[name] for name in names] == found
    assert getattr(routers, on_package) is member


def test_a_module_outside_the_platform_stays_dropped(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "zzoutside", sys)
    with preserved_own_modules():
        drop_package_modules(interactions.__name__)
        del sys.modules["zzoutside"]
    assert "zzoutside" not in sys.modules
