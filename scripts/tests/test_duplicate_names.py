"""The duplicate-name scan: what each kind of definition is read from, and which repeats are violations."""

from __future__ import annotations

from pathlib import Path

import pytest
from _tree_support import write_tree

from _whole_repo_checks.duplicate_names import (
    Definition,
    duplicates,
    find_duplicate_names,
    plugin_route_definitions,
    python_definitions,
    setting_definitions,
    skeleton_route_definitions,
    typescript_definitions,
)
from _whole_repo_checks.node_tools import NodeToolError
from _whole_repo_checks.shipped import shipped_packages

_WORKSPACE = '[tool.uv.workspace]\nmembers = ["packages/*"]\n'
_ALPHA, _BETA, _GAMMA, _DELTA = (Path("packages", name) for name in ("alpha", "beta", "gamma", "delta"))

_DESCRIPTOR = """
spec_version: 1
namespace: sample
name: beta
package: beta
version: 1.0.0
description: A sample plugin.
license: Apache-2.0
contract: '>=1,<2'
categories: [channels]
provides:
  - kind: channel
    name: beta
    module: names_beta
    description: A sample channel.
    routes:
      base: channels/beta
      paths:
        - {path: '/chat/{identity}', methods: [GET, POST], public: true}
"""


# A module of each package, which defines nothing public.
_MODELS = {"packages/alpha/src/names_alpha/models.py": "", "packages/beta/src/names_beta/models.py": ""}


def _event_in(*packages: Path) -> list[Definition]:
    return [Definition("name", "Event", package, f"{package}/a.py:1") for package in packages]


def _workspace(root: Path, files: dict[str, str]) -> Path:
    members = {"pyproject.toml": _WORKSPACE, "packages/alpha/pyproject.toml": "", "packages/beta/pyproject.toml": ""}
    empty = {"packages/alpha/src/names_alpha/__init__.py": "", "packages/beta/src/names_beta/__init__.py": ""}
    return write_tree(root, {**members, **empty, **files})


def test_a_public_python_name_two_packages_define_is_found(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path,
        {
            "packages/alpha/src/names_alpha/a.py": (
                "class Event: ...\ntry:\n    def send(): ...\nexcept ImportError:\n    pass\n"
                "type Payload = str\nclass Extended: ...\nclass Read: ...\nclass Typed: ...\ndef one(): ...\n"
                "Action = str\nlimit: int = 1\nbare: int\n"
            ),
            "packages/beta/src/names_beta/__init__.py": "from names_alpha.a import Payload\n",
            "packages/beta/src/names_beta/b.py": (
                "from names_alpha import a\n"
                "from names_alpha.a import Extended as Base, Event as Theirs, send as theirs\n"
                "class Extended(Base): ...\nclass Read(a.Read): ...\nclass Typed(a.Typed[int]): ...\n"
                "class Event: ...\nasync def send(): ...\ndef two(): ...\n"
                "Action = bytes\nlimit: int = 2\nbare = 1\n"
            ),
        },
    )
    found = {violation.key: violation for violation in duplicates(python_definitions(root, shipped_packages(root)))}
    assert sorted(found) == [
        f"name {name}: {package}" for name in ("Action", "Event", "limit", "send") for package in (_ALPHA, _BETA)
    ]
    event = found["name Event: packages/beta"]
    assert event.place == "packages/beta/src/names_beta/b.py:6"
    assert event.what == "the public name Event, which another package defines too"


@pytest.mark.parametrize(
    "text",
    [
        "from names_beta import models\nEvent = models.Event\n",
        "import names_beta.models\nEvent = names_beta.models.Event\n",
        "from names_beta import models as M\nEvent: TypeAlias = M.Event\n",
        "from . import models\nEvent = models.Event\n",
        "try:\n    import models\n    Event = models.Event\nexcept ImportError:\n    pass\n",
        "import os\ngetcwd = os.getcwd\n",
        "import outside.models as M\nEvent = M.Event\n",
    ],
)
def test_the_same_name_read_off_an_imported_module_defines_nothing(tmp_path: Path, text: str) -> None:
    root = _workspace(tmp_path, {"packages/alpha/src/names_alpha/a.py": text, **_MODELS})
    assert python_definitions(root, shipped_packages(root)) == []


@pytest.mark.parametrize(
    "text",
    [
        "from names_beta import models\nEvent = models.Other\n",
        "from names_beta import models\nEvent = models.Event | None\n",
        "from names_beta import models\nEvent = models.Event[int]\n",
        "from names_beta import models\nEvent = models.Event()\n",
        "from names_beta import models\nEvent = [models.Event]\n",
        "from names_beta import models\nEvent = models.made().Event\n",
        "from names_beta import models\nEvent = models.table[0].Event\n",
        "from names_beta import models\nEvent = models[0].Event\n",
        "from names_beta import models\ntype Event = models.Event\n",
        "from names_beta import Held\nEvent = Held.Event\n",
        "from names_beta import Held as held\nEvent = held.Event\n",
        "from names_beta import models\nEvent = models.Held.Event\n",
        "from names_beta.models import held\nEvent = held.Event\n",
        "from names_beta import models\nEvent = models.held.Event\n",
        "from outside import models\nEvent = models.Event\n",
        "import outside\nEvent = outside.models.Event\n",
        "_made = make()\nEvent = _made.Event\n",
        "def _step():\n    import models\n\nEvent = models.Event\n",
    ],
)
def test_every_other_assignment_defines_its_name(tmp_path: Path, text: str) -> None:
    root = _workspace(tmp_path, {"packages/alpha/src/names_alpha/a.py": text, **_MODELS})
    assert [definition.name for definition in python_definitions(root, shipped_packages(root))] == ["Event"]


def test_a_name_of_a_module_alone_a_registry_or_a_convention_is_not_read(tmp_path: Path) -> None:
    text = (
        "logger = get_logger()\n_LIMIT = 1\n__all__ = []\ndef _step(): ...\ndef main(): ...\n"
        "@app.command('list')\ndef listing(): ...\n@app.route('list')\ndef read(): ...\n"
    )
    root = _workspace(
        tmp_path,
        {"packages/alpha/src/names_alpha/a.py": text, "packages/beta/src/names_beta/b.py": text},
    )
    assert {definition.name for definition in python_definitions(root, shipped_packages(root))} == {"read"}


def test_each_name_of_an_assignment_with_several_is_judged_on_its_own(tmp_path: Path) -> None:
    text = "from names_beta import models\nOther = Event = models.Event\nFirst = Second = 1\n"
    root = _workspace(tmp_path, {"packages/alpha/src/names_alpha/a.py": text, **_MODELS})
    assert [item.name for item in python_definitions(root, shipped_packages(root))] == ["Other", "First", "Second"]


def test_every_form_of_a_typescript_export_is_read_and_a_re_export_is_not(tmp_path: Path) -> None:
    root = write_tree(
        tmp_path,
        {
            "one/package.json": "{}",
            "one/src/a.ts": (
                "import { outside } from './b';\nexport const { first, rest: [second] } = made;\n"
                "export interface Shape {}\nexport type Word = string;\nfunction later() {}\n"
                "export { later as named };\nexport { outside };\nexport { far } from './b';\n"
                "export * from './b';\nexport default function main() {}\n"
            ),
            "one/src/a.test.ts": "export const tested = 1;\n",
            "two/package.json": "{}",
            "two/run.js": "const helper = 1;\nmodule.exports = { helper, renamed: helper };\n",
            "loose/check.mjs": "export async function check() {}\n",
        },
    )
    found = {(str(item.package), item.name, item.place) for item in typescript_definitions(root)}
    assert found == {
        (".", "check", "loose/check.mjs:1"),
        ("one", "first", "one/src/a.ts:2"),
        ("one", "second", "one/src/a.ts:2"),
        ("one", "Shape", "one/src/a.ts:3"),
        ("one", "Word", "one/src/a.ts:4"),
        ("one", "named", "one/src/a.ts:6"),
        ("two", "helper", "two/run.js:2"),
        ("two", "renamed", "two/run.js:2"),
    }


def test_the_same_name_read_off_a_namespace_import_defines_nothing(tmp_path: Path) -> None:
    root = write_tree(
        tmp_path,
        {
            "package.json": "{}",
            "a.ts": (
                "import * as ns from './b';\nimport type * as types from './b';\nimport { held } from './b';\n"
                "export const sent = ns.sent;\nexport type Word = types.Word;\nexport const typed: string = ns.typed;\n"
                "export const renamed = ns.other;\nexport const built = ns.built();\nexport const inner = held.inner;\n"
                "export type Listed = types.Listed<string>;\nexport type Wide = types.Wide | null;\n"
                "export const deep = ns.held.deep;\n"
            ),
        },
    )
    assert [item.name for item in typescript_definitions(root)] == [
        "renamed",
        "built",
        "inner",
        "Listed",
        "Wide",
        "deep",
    ]


def test_a_typescript_file_that_does_not_parse_is_refused(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {"package.json": "{}", "a.ts": "export const = ;\n"})
    with pytest.raises(NodeToolError, match=r"a\.ts: "):
        typescript_definitions(root)


def test_an_environment_key_two_packages_read_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = (
        "from pydantic import AliasChoices, Field\n"
        "from pydantic_settings import SettingsConfigDict\n"
        "from tai42_kit.settings import TaiBaseSettings\n\n\n"
        "class SampleSettings(TaiBaseSettings):\n"
        '    """Sample settings."""\n\n'
        '    model_config = SettingsConfigDict(env_prefix="{prefix}")\n\n'
        '    token: str = Field(default="", description="A sample token.", {alias})\n'
    )
    alias = 'validation_alias=AliasChoices("OTHER_TOKEN", "names_sample_token")'
    root = _workspace(
        tmp_path,
        {
            "packages/alpha/src/names_alpha/settings.py": settings.format(prefix="NAMES_SAMPLE_", alias=""),
            "packages/beta/src/names_beta/settings.py": settings.format(prefix="NAMES_BETA_", alias=alias),
        },
    )
    for package in ("alpha", "beta"):
        monkeypatch.syspath_prepend(str(root / "packages" / package / "src"))
    alpha, beta = duplicates(setting_definitions(shipped_packages(root)))
    assert alpha.key == "setting NAMES_SAMPLE_TOKEN: packages/alpha"
    assert alpha.place == "packages/alpha/src/names_alpha/settings.py (SampleSettings)"
    assert beta.key == "setting NAMES_SAMPLE_TOKEN: packages/beta"


def test_a_route_is_its_method_and_full_path_whatever_its_parameters_are_named(tmp_path: Path) -> None:
    root = _workspace(tmp_path, {"packages/beta/src/names_beta/tai-plugin.yml": _DESCRIPTOR})
    routes = plugin_route_definitions(root, shipped_packages(root))
    assert [route.name for route in routes] == ["GET /api/channels/beta/chat/{}", "POST /api/channels/beta/chat/{}"]
    other = Definition("route", routes[0].name, _ALPHA, "elsewhere")
    assert [found.key for found in duplicates([*routes, other])] == [
        "route GET /api/channels/beta/chat/{}: packages/alpha",
        "route GET /api/channels/beta/chat/{}: packages/beta",
    ]


def test_the_skeleton_routes_are_read_from_its_registry() -> None:
    assert "GET /health" in {route.name for route in skeleton_route_definitions()}


def test_a_name_defined_twice_in_one_package_is_no_violation() -> None:
    assert duplicates([Definition("name", "Event", _ALPHA, "a:1"), Definition("name", "Event", _ALPHA, "b:1")]) == []


def test_two_modules_of_one_package_are_one_violation() -> None:
    again = Definition("name", "Event", _ALPHA, "packages/alpha/b.py:1")
    alpha, beta = duplicates([*_event_in(_ALPHA, _BETA), again])
    assert (alpha.key, alpha.place) == ("name Event: packages/alpha", "packages/alpha/a.py:1, packages/alpha/b.py:1")
    assert beta.key == "name Event: packages/beta"


def test_a_package_that_joins_or_leaves_changes_no_other_key() -> None:
    def keys(*packages: Path) -> list[str]:
        return [found.key for found in duplicates(_event_in(*packages))]

    alpha, beta, gamma, delta = (f"name Event: {package}" for package in (_ALPHA, _BETA, _GAMMA, _DELTA))
    assert keys(_ALPHA, _BETA, _GAMMA) == [alpha, beta, gamma]
    assert keys(_ALPHA, _GAMMA) == [alpha, gamma]
    assert keys(_ALPHA, _BETA, _GAMMA, _DELTA) == [alpha, beta, delta, gamma]
    assert keys(_ALPHA) == []


def test_a_third_definition_counts_beside_one_that_extends_the_first() -> None:
    first = Definition("name", "Event", _ALPHA, "a:1")
    extending = Definition("name", "Event", _BETA, "b:1", frozenset({_ALPHA}))
    third = Definition("name", "Event", _GAMMA, "c:1")
    assert [found.key for found in duplicates([first, extending, third])] == [
        "name Event: packages/alpha",
        "name Event: packages/gamma",
    ]


def test_a_kind_the_tree_shows_none_of_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _workspace(tmp_path, {})
    for package in ("alpha", "beta"):
        monkeypatch.syspath_prepend(str(root / "packages" / package / "src"))
    with pytest.raises(ValueError, match="found no names, no TypeScript exports, no environment keys, no plugin rout"):
        find_duplicate_names(root)
