"""The import-layer check, over a made-up workspace laid out like the real one."""

from __future__ import annotations

from pathlib import Path

import pytest
from _tree_support import write_tree

from _whole_repo_checks.import_layers import graph_roots, python_crossings, typescript_crossings
from _whole_repo_checks.node_tools import NodeToolError
from _whole_repo_checks.shipped import ShippedPackage, shipped_packages

_MEMBERS = ("core/contract", "core/kit", "core/cli", "core/skeleton", "plugins/one", "plugins/two", "e2e")
_BELOW = "Each package imports only the packages below it"

_TSCONFIG = '{"compilerOptions": {"moduleResolution": "bundler", "paths": {"@/*": ["./public-src/*"]}}}'
_WEB = "plugins/channel-web"


def _name(member: str) -> str:
    return f"layers_{member.rpartition('/')[2]}"


def _packages(root: Path, monkeypatch: pytest.MonkeyPatch, modules: dict[str, str]) -> list[ShippedPackage]:
    """The packages of a workspace of one package a member, with ``modules`` added: ``<member>:<path>`` to text."""
    files = {"pyproject.toml": '[tool.uv.workspace]\nmembers = ["core/*", "plugins/*", "e2e"]\n'}
    for member in _MEMBERS:
        files |= {f"{member}/pyproject.toml": "", f"{member}/src/{_name(member)}/__init__.py": ""}
        monkeypatch.syspath_prepend(str(root / member / "src"))
    for place, text in modules.items():
        member, _, path = place.partition(":")
        files[f"{member}/src/{_name(member)}/{path}"] = text
    return shipped_packages(write_tree(root, files))


def test_imports_of_the_packages_below_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    modules = {
        "core/kit:a.py": "import layers_contract\n",
        "core/cli:a.py": "import layers_contract\n",
        "core/skeleton:a.py": "import layers_kit, layers_contract\n",
        "plugins/one:a.py": "from layers_kit import a\n",
        "e2e:a.py": "import layers_skeleton, layers_one, layers_two, layers_cli\n",
    }
    assert python_crossings(_packages(tmp_path, monkeypatch, modules)) == []


@pytest.mark.parametrize(
    ("member", "imported"),
    [
        ("core/contract", "layers_kit"),
        ("core/kit", "layers_cli"),
        ("core/cli", "layers_kit"),
        ("core/kit", "layers_skeleton"),
        ("core/skeleton", "layers_one"),
        ("plugins/one", "layers_two"),
        ("plugins/one", "layers_skeleton"),
        ("plugins/one", "layers_e2e"),
    ],
)
def test_an_import_across_the_layers_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str, imported: str
) -> None:
    text = f"from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import {imported}\n"
    [found] = python_crossings(_packages(tmp_path, monkeypatch, {f"{member}:a.py": text}))
    assert found.key == f"python {_name(member)}.a -> {imported}"
    assert found.place == f"{member}/src/{_name(member)}/a.py:4"
    assert found.what.endswith(_BELOW)


def test_a_plugin_importing_the_client_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    [found] = python_crossings(_packages(tmp_path, monkeypatch, {"plugins/one:a.py": "import layers_cli\n"}))
    assert found.what == "layers_one.a imports layers_cli: No plugin imports the command-line client"


def test_every_crossing_import_is_its_own_violation_and_what_leads_to_it_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    modules = {
        "plugins/one:a.py": "from layers_two import x, y\n",
        "plugins/one:b.py": "from layers_two import x\n",
        "plugins/one:c.py": "from layers_one import a\n",
        "plugins/two:x.py": "from layers_two import y\n",
        "plugins/two:y.py": "",
    }
    assert sorted(found.key for found in python_crossings(_packages(tmp_path, monkeypatch, modules))) == [
        "python layers_one.a -> layers_two.x",
        "python layers_one.a -> layers_two.y",
        "python layers_one.b -> layers_two.x",
    ]


def test_an_import_in_a_directory_without_an_init_file_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    modules = {
        "core/skeleton:sub/__init__.py": "",
        "core/skeleton:sub/bare/deeper/a.py": "import layers_two\n",
        "core/skeleton:sub/bare/b.py": "",
    }
    packages = _packages(tmp_path, monkeypatch, modules)
    skeleton = next(package for package in packages if package.name == "layers_skeleton")
    assert graph_roots(skeleton) == ["layers_skeleton", "layers_skeleton.sub.bare"]
    assert [found.key for found in python_crossings(packages)] == [
        "python layers_skeleton.sub.bare.deeper.a -> layers_two"
    ]


def test_a_module_the_graph_misses_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    packages = _packages(tmp_path, monkeypatch, {"plugins/one:a.b.py": ""})
    with pytest.raises(ValueError, match=r"misses layers_one\.a\.b"):
        python_crossings(packages)


def test_a_package_in_no_layer_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    packages = _packages(tmp_path, monkeypatch, {})
    stray = ShippedPackage("layers_two", Path("core/stray"), {"layers_two": Path("plugins/two/src/layers_two")})
    with pytest.raises(ValueError, match=r"\['layers_two'\] in no layer"):
        python_crossings([*(package for package in packages if package.name != "layers_two"), stray])


def test_each_typescript_rule_is_held(tmp_path: Path) -> None:
    root = write_tree(
        tmp_path,
        {
            f"{_WEB}/tsconfig.json": _TSCONFIG,
            f"{_WEB}/public-src/words.ts": "export type Word = string;\n",
            f"{_WEB}/public-src/page.ts": "import { panel } from '../studio-src/panel';\nconsole.log(panel);\n",
            f"{_WEB}/public-src/fine.ts": "import type { Word } from '@/words';\nexport type Fine = Word;\n",
            f"{_WEB}/studio-src/panel.ts": "import type { Word } from '@/words';\nexport const panel: Word = '';\n",
            f"{_WEB}/package.json": "{}",
            "e2e/playwright-target/package.json": "{}",
            "e2e/playwright-target/index.ts": "import '../ui/helpers';\n",
            "e2e/ui/package.json": "{}",
            "e2e/ui/helpers.ts": "export {};\n",
            "e2e/ui/suite.ts": "import '../playwright-target/index';\n",
            "scripts/release-please/run.js": "require('../../e2e/ui/helpers.ts');\n",
        },
    )
    assert sorted(found.key for found in typescript_crossings(root)) == [
        "typescript packages-apart: e2e/playwright-target/index.ts -> e2e/ui/helpers.ts",
        "typescript packages-apart: scripts/release-please/run.js -> e2e/ui/helpers.ts",
        f"typescript page-apart-from-studio: {_WEB}/public-src/page.ts -> {_WEB}/studio-src/panel.ts",
        f"typescript studio-apart-from-page: {_WEB}/studio-src/panel.ts -> {_WEB}/public-src/words.ts",
    ]


def test_typescript_imports_inside_a_package_pass(tmp_path: Path) -> None:
    root = write_tree(
        tmp_path,
        {
            f"{_WEB}/tsconfig.json": _TSCONFIG,
            f"{_WEB}/package.json": "{}",
            f"{_WEB}/public-src/words.ts": "export type Word = string;\n",
            f"{_WEB}/public-src/page.ts": "import type { Word } from '@/words';\nexport type Page = Word;\n",
            "e2e/ui/package.json": "{}",
            "e2e/ui/helpers.ts": "export {};\n",
            "e2e/ui/suite.ts": "import './helpers';\n",
        },
    )
    assert typescript_crossings(root) == []


def test_a_package_no_rule_names_is_kept_apart_from_every_other(tmp_path: Path) -> None:
    root = write_tree(
        tmp_path,
        {
            f"{_WEB}/tsconfig.json": _TSCONFIG,
            f"{_WEB}/package.json": "{}",
            f"{_WEB}/studio-src/panel.ts": "import '../inner/deep/own';\n",
            f"{_WEB}/inner/package.json": "{}",
            f"{_WEB}/inner/deep/own.ts": "import './other';\n",
            f"{_WEB}/inner/deep/other.ts": "import 'node:fs';\nimport '../../studio-src/panel';\n",
            "plugins/new/package.json": "{}",
            "plugins/new/src/a.ts": "import '../../channel-web/studio-src/panel';\nimport '../../../root';\n",
            "root.ts": "export {};\n",
        },
    )
    assert sorted(found.key for found in typescript_crossings(root)) == [
        f"typescript packages-apart: {_WEB}/inner/deep/other.ts -> {_WEB}/studio-src/panel.ts",
        f"typescript packages-apart: {_WEB}/studio-src/panel.ts -> {_WEB}/inner/deep/own.ts",
        f"typescript packages-apart: plugins/new/src/a.ts -> {_WEB}/studio-src/panel.ts",
        "typescript packages-apart: plugins/new/src/a.ts -> root.ts",
    ]


def test_the_files_of_no_package_import_one_another_and_no_package(tmp_path: Path) -> None:
    root = write_tree(
        tmp_path,
        {
            f"{_WEB}/tsconfig.json": _TSCONFIG,
            f"{_WEB}/page.ts": "export {};\n",
            "one/package.json": "{}",
            "one/a.mjs": "import '../action/lib/pick.mjs';\nimport '../action/data.json';\nimport './fine.mjs';\n",
            "one/fine.mjs": "import 'node:fs';\nimport 'fs';\nimport 'absent/deep.js';\nimport 'installed';\n",
            "action/data.json": "{}",
            "action/check.mjs": "import './lib/pick.mjs';\nimport '../root.config.mjs';\n",
            "action/lib/pick.mjs": "export const pick = 1;\n",
            "action/reach.mjs": "import '../one/a.mjs';\n",
            "root.config.mjs": "export default {};\n",
        },
    )
    library = root / "node_modules/installed/index.js"
    library.parent.mkdir(parents=True)
    library.touch()
    assert sorted(found.key for found in typescript_crossings(root)) == [
        "typescript packages-apart: action/reach.mjs -> one/a.mjs",
        "typescript packages-apart: one/a.mjs -> action/data.json",
        "typescript packages-apart: one/a.mjs -> action/lib/pick.mjs",
    ]


def test_a_missing_alias_configuration_and_a_tree_with_no_script_are_refused(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {"README.md": ""})
    with pytest.raises(ValueError, match="no TypeScript or JavaScript file"):
        typescript_crossings(root)
    with pytest.raises(NodeToolError, match=r"tsconfig\.json"):
        typescript_crossings(write_tree(tmp_path, {"e2e/ui/helpers.ts": ""}))
