"""The installed-spec walk: each installed distribution's packaged ``tai-plugin.yml``, read import-free.

Distributions are laid out the way pip leaves them and read from their installed metadata alone.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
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
