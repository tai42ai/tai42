"""The installed-spec walk: each installed distribution's packaged ``tai-plugin.yml``, read import-free.

Distributions are laid out the way pip leaves them and read from their installed metadata alone.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType

import pytest
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME
from tests.db._hook_editable import DIST as HOOK_DIST
from tests.db._hook_editable import lay_out as lay_out_hook_editable
from tests.db._hook_editable import spec_yaml as hook_editable_spec

from tai42_skeleton.marketplace.errors import MarketplaceError
from tai42_skeleton.marketplace.installed_packages import installed_packages
from tai42_skeleton.marketplace.installed_specs import (
    InstalledSpecError,
    LocatedSpec,
    UnlocatablePackages,
    installed_plugin_specs,
    located_package_root,
)

_SPEC = (
    "spec_version: 1\n"
    "namespace: acme\n"
    "name: widget\n"
    "package: acme-widget\n"
    "version: 1.0.0\n"
    "description: A neutral plugin\n"
    "license: Apache-2.0\n"
    "contract: '>=0.1,<1000'\n"
    "categories: [dev]\n"
    "provides:\n"
    "  - kind: tool\n"
    "    name: w\n"
    "    module: acme_widget.tools\n"
    "    description: d\n"
)


def _install(site: Path, dist: str, files: dict[str, str]) -> None:
    """Lay ``files`` (site-relative path to text) into ``site`` with a ``.dist-info`` recording them, as pip does."""
    for relative, body in files.items():
        (site / relative).parent.mkdir(parents=True, exist_ok=True)
        (site / relative).write_text(body, encoding="utf-8")
    info = site / f"{dist.replace('-', '_')}-1.0.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.0.0\n", encoding="utf-8")
    rows = [*files, f"{info.name}/METADATA", f"{info.name}/RECORD"]
    (info / "RECORD").write_text("".join(f"{row},,\n" for row in rows), encoding="utf-8")


def _walk(*sites: Path) -> tuple[list[LocatedSpec], list[UnlocatablePackages]]:
    return installed_plugin_specs(installed_packages([str(site) for site in sites]).distributions.values())


def test_a_packaged_spec_is_located_with_its_package_root(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _install(site, "acme-widget", {"acme_widget/__init__.py": "", "acme_widget/tai-plugin.yml": _SPEC})
    located, unlocatable = _walk(site)
    assert unlocatable == []
    [(spec, root)] = located
    assert spec.ref == "acme/widget"
    assert Path(str(root)) == site / "acme_widget"


def test_a_distribution_packaging_no_spec_is_not_a_plugin(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _install(site, "acme-helper", {"acme_helper/__init__.py": ""})
    assert _walk(site) == ([], [])


def test_a_spec_below_the_top_level_package_is_not_the_plugin_spec(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _install(site, "acme-widget", {"acme_widget/__init__.py": "", "acme_widget/templates/tai-plugin.yml": "x: 1\n"})
    assert _walk(site) == ([], [])


def test_the_spec_is_read_without_importing_the_package(tmp_path: Path) -> None:
    site = tmp_path / "site"
    body = "raise RuntimeError('the installed-spec walk imported a plugin package')\n"
    _install(site, "acme-widget", {"acme_widget/__init__.py": body, "acme_widget/tai-plugin.yml": _SPEC})
    [(spec, _root)], _ = _walk(site)
    assert spec.name == "widget"
    assert "acme_widget" not in sys.modules


def test_a_hook_served_editable_install_is_listed_unlocatable(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _install(site, "acme-widget", {"acme_widget/__init__.py": "", "acme_widget/tai-plugin.yml": _SPEC})
    install = lay_out_hook_editable(tmp_path / "hook", "editables", spec_text=hook_editable_spec())
    located, unlocatable = _walk(site, install.site)
    assert [spec.ref for spec, _root in located] == ["acme/widget"]
    assert unlocatable == [UnlocatablePackages(distribution=HOOK_DIST)]


def test_a_distribution_packaging_several_specs_is_refused(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _install(site, "acme-widget", {"acme_widget_a/tai-plugin.yml": _SPEC, "acme_widget_b/tai-plugin.yml": _SPEC})
    with pytest.raises(InstalledSpecError, match=r"'acme-widget' packages several tai-plugin\.yml"):
        _walk(site)


def test_a_malformed_spec_is_refused_naming_the_distribution(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _install(site, "acme-widget", {"acme_widget/__init__.py": "", "acme_widget/tai-plugin.yml": "spec_version: 1\n"})
    refusal = r"invalid plugin spec packaged in distribution 'acme-widget'"
    with pytest.raises(InstalledSpecError, match=refusal) as refused:
        _walk(site)
    assert isinstance(refused.value, MarketplaceError)


def test_a_spec_holding_an_impossible_date_names_its_plugin(tmp_path: Path) -> None:
    site = tmp_path / "site"
    spec = _SPEC.replace("version: 1.0.0", "version: 2024-13-45")
    _install(site, "acme-widget", {"acme_widget/__init__.py": "", "acme_widget/tai-plugin.yml": spec})
    with pytest.raises(InstalledSpecError, match=r"acme-widget.*month must be in 1\.\.12"):
        _walk(site)


def test_a_namespace_packages_spec_is_located_before_its_import_as_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, described = tmp_path / "first" / "acme_widget", tmp_path / "second" / "acme_widget"
    code.mkdir(parents=True)
    described.mkdir(parents=True)
    (code / "tools.py").write_text("", encoding="utf-8")
    (described / PLUGIN_SPEC_FILENAME).write_text(_SPEC, encoding="utf-8")
    monkeypatch.syspath_prepend(str(described.parent))
    monkeypatch.syspath_prepend(str(code.parent))
    monkeypatch.delitem(sys.modules, "acme_widget", raising=False)
    try:
        before = located_package_root("acme_widget")
        assert before is not None
        assert "acme_widget" not in sys.modules
        importlib.import_module("acme_widget")
        after = located_package_root("acme_widget")
        assert after is not None
        located = [Path(str(root.joinpath(PLUGIN_SPEC_FILENAME))) for root in (before, after)]
        assert located == [described / PLUGIN_SPEC_FILENAME] * 2
    finally:
        sys.modules.pop("acme_widget", None)


def _hollow_spec(fullname: str, location: str) -> ModuleSpec | None:
    if fullname != "acme_hollow":
        return None
    spec = ModuleSpec(fullname, None, is_package=True)
    spec.submodule_search_locations = [location]
    return spec


def _serve_by_a_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve ``acme_hollow`` through a path hook answering a ``sys.path`` entry that is no directory."""
    sentinel = "acme-hollow.__path_hook__"

    class Finder:
        @staticmethod
        def find_spec(fullname: str, target: object = None) -> ModuleSpec | None:
            return _hollow_spec(fullname, sentinel)

    def hook(path: str) -> type[Finder]:
        if path != sentinel:
            raise ImportError
        return Finder

    monkeypatch.setattr(sys, "path_hooks", [*sys.path_hooks, hook])
    monkeypatch.setattr(sys, "path", [*sys.path, sentinel])
    monkeypatch.setattr(sys, "path_importer_cache", dict(sys.path_importer_cache))


def _serve_at_a_virtual_location(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve ``acme_hollow`` through a finder whose one location lies under a file."""

    class Finder:
        @staticmethod
        def find_spec(fullname: str, path: object = None, target: object = None) -> ModuleSpec | None:
            return _hollow_spec(fullname, str(Path(__file__) / fullname))

    monkeypatch.setattr(sys, "meta_path", [Finder, *sys.meta_path])


@pytest.mark.parametrize("serve", [_serve_by_a_sentinel, _serve_at_a_virtual_location])
def test_a_namespace_with_no_directory_portion_packages_no_spec_before_its_import_as_after(
    monkeypatch: pytest.MonkeyPatch, serve: Callable[[pytest.MonkeyPatch], None]
) -> None:
    serve(monkeypatch)
    importlib.invalidate_caches()
    try:
        assert located_package_root("acme_hollow") is None
        assert "acme_hollow" not in sys.modules
        importlib.import_module("acme_hollow")
        assert located_package_root("acme_hollow") is None
    finally:
        sys.modules.pop("acme_hollow", None)


def test_a_reader_with_files_is_read_whatever_its_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "acme_duck"
    package.mkdir()
    (package / "tools.py").write_text("", encoding="utf-8")
    (package / PLUGIN_SPEC_FILENAME).write_text(_SPEC, encoding="utf-8")

    class Reader:
        def files(self) -> Path:
            return package

    class PackageLoader(Loader):
        def create_module(self, spec: ModuleSpec) -> None:
            return None

        def exec_module(self, module: ModuleType) -> None:
            pass

        def get_resource_reader(self, name: str) -> Reader:
            return Reader()

    class Finder:
        @staticmethod
        def find_spec(fullname: str, path: object = None, target: object = None) -> ModuleSpec | None:
            if fullname != "acme_duck":
                return None
            spec = ModuleSpec(fullname, PackageLoader(), is_package=True)
            spec.submodule_search_locations = [str(package)]
            return spec

    monkeypatch.setattr(sys, "meta_path", [Finder, *sys.meta_path])
    monkeypatch.delitem(sys.modules, "acme_duck", raising=False)
    try:
        before = located_package_root("acme_duck")
        assert before is not None
        assert "acme_duck" not in sys.modules
        importlib.import_module("acme_duck")
        after = located_package_root("acme_duck")
        assert after is not None
        located = [Path(str(root.joinpath(PLUGIN_SPEC_FILENAME))) for root in (before, after)]
        assert located == [package / PLUGIN_SPEC_FILENAME] * 2
    finally:
        sys.modules.pop("acme_duck", None)
