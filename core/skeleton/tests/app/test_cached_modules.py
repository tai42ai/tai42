"""What putting the cached modules back leaves of ``sys.modules`` and of each parent package's attributes."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_skeleton.app.cached_modules import CachedModules

_PACKAGE = "zzcached"
_OTHER = "zzcachedother"


@pytest.fixture(autouse=True)
def package(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """A package with two submodules, one shadowed by a function of its name, and a module beside it."""
    directory = tmp_path / _PACKAGE
    directory.mkdir()
    (directory / "__init__.py").write_text(f"from {_PACKAGE}.shadowed import shadowed\n")
    (directory / "shadowed.py").write_text("def shadowed(): ...\n")
    (directory / "leaf.py").write_text("")
    (directory / "added.py").write_text("")
    (tmp_path / f"{_OTHER}.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield
    for name in [name for name in sys.modules if name.partition(".")[0] in (_PACKAGE, _OTHER)]:
        del sys.modules[name]


def _import_again(*names: str) -> None:
    for name in names:
        sys.modules.pop(name, None)
    for name in names:
        importlib.import_module(name)


def test_a_dropped_module_is_cached_again() -> None:
    leaf = importlib.import_module(f"{_PACKAGE}.leaf")
    before = CachedModules.taken()
    del sys.modules[f"{_PACKAGE}.leaf"]

    before.put_back()

    assert sys.modules[f"{_PACKAGE}.leaf"] is leaf


def test_a_module_imported_again_gives_way_in_the_cache_and_in_its_kept_package() -> None:
    leaf = importlib.import_module(f"{_PACKAGE}.leaf")
    package = sys.modules[_PACKAGE]
    before = CachedModules.taken()
    _import_again(f"{_PACKAGE}.leaf")
    assert package.leaf is not leaf

    before.put_back()

    assert sys.modules[f"{_PACKAGE}.leaf"] is leaf
    assert package.leaf is leaf


def test_a_name_the_package_gave_something_else_holds_it_again() -> None:
    package = importlib.import_module(_PACKAGE)
    function = package.shadowed
    before = CachedModules.taken()
    _import_again(f"{_PACKAGE}.shadowed")
    assert package.shadowed is not function

    before.put_back()

    assert package.shadowed is function


def test_a_module_added_to_a_package_put_back_leaves_and_imports_into_that_package() -> None:
    package = importlib.import_module(_PACKAGE)
    before = CachedModules.taken()
    _import_again(_PACKAGE, f"{_PACKAGE}.added")

    before.put_back()

    assert f"{_PACKAGE}.added" not in sys.modules
    assert importlib.import_module(f"{_PACKAGE}.added") is package.added


def test_a_module_added_elsewhere_stays() -> None:
    importlib.import_module(f"{_PACKAGE}.leaf")
    before = CachedModules.taken()
    _import_again(f"{_PACKAGE}.leaf")
    added = [importlib.import_module(name) for name in (_OTHER, f"{_PACKAGE}.added")]

    before.put_back()

    assert [sys.modules[_OTHER], sys.modules[f"{_PACKAGE}.added"]] == added
