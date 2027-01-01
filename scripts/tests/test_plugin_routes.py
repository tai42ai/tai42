"""The routes read from the plugin file of a made-up package."""

from __future__ import annotations

from pathlib import Path

import pytest
from _tree_support import write_tree
from tai42_kit.plugins.spec import PluginSpecLoadError

from _whole_repo_checks.plugin_routes import declared_routes
from _whole_repo_checks.shipped import ShippedPackage

_FILE = "plugins/one/src/one/tai-plugin.yml"
_SPEC = """
spec_version: 1
namespace: sample
name: one
package: one
version: 1.0.0
description: A sample plugin.
license: Apache-2.0
contract: '>=1,<2'
categories: [channels]
provides:
  - kind: channel
    name: one
    module: one
    description: A sample channel.
    routes:
      base: channels/one
      paths:
        - {path: '/chat/{identity}', methods: [GET, POST], public: true}
"""
_PACKAGE = ShippedPackage("one", Path("plugins/one"), {})


def test_a_declared_route_carries_its_row_and_its_full_path(tmp_path: Path) -> None:
    [route] = declared_routes(write_tree(tmp_path, {_FILE: _SPEC}), _PACKAGE)
    assert (route.file, route.path) == (Path(_FILE), "/api/channels/one/chat/{identity}")
    assert (route.row.path, route.row.public) == ("/chat/{identity}", True)


def test_a_package_with_no_plugin_file_declares_none(tmp_path: Path) -> None:
    assert declared_routes(tmp_path, _PACKAGE) == []


def test_a_plugin_file_that_repeats_a_key_is_refused(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {_FILE: f"{_SPEC}name: two\n"})
    with pytest.raises(PluginSpecLoadError, match="duplicate mapping key"):
        declared_routes(root, _PACKAGE)
