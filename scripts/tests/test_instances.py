"""Which expressions of made-up modules stand for a class of a library, or for an instance of one."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from _tree_support import write_tree

from _whole_repo_checks.instances import Instances, library_classes, shipped_classes
from _whole_repo_checks.shipped import ShippedPackage
from _whole_repo_checks.source_calls import SourceModule, source_calls, source_modules


def _modules(root: Path, **sources: str) -> list[SourceModule]:
    files = {name: f"{name}.py" for name in sources}
    write_tree(root, {files[name]: source for name, source in sources.items()})
    return source_modules(root, [ShippedPackage("sample", Path(), {name: Path(files[name]) for name in sources})])


def test_a_class_is_followed_through_the_classes_that_extend_it_and_its_other_names(tmp_path: Path) -> None:
    source = (
        "import web\nclass Own(web.Server[int]): ...\nclass Deeper(Own): ...\nAlias = Deeper\n"
        "class Other: ...\nclass Named(other.Server): ...\n"
    )
    modules = _modules(tmp_path, a=source)
    assert library_classes(modules, {"Server"}, {"web"}).own == {"Own", "Deeper", "Alias"}
    assert shipped_classes(modules, "Own").own == {"Own", "Deeper", "Alias"}


@pytest.mark.parametrize(
    ("call", "makes"),
    [
        ("Server('a')", True),
        ("Server[int]('a')", True),
        ("Server.from_spec(spec)", True),
        ("partial(Server, 'a')", True),
        ("isinstance(value, Server)", False),
        ("Other(server)", False),
        ("own.Server('a')", False),
    ],
)
def test_a_call_makes_a_class_by_calling_it_or_handing_it_over(tmp_path: Path, call: str, makes: bool) -> None:
    modules = _modules(tmp_path, a=f"from web import Server\nimport own\n{call}\n")
    [made] = source_calls(modules)
    assert library_classes(modules, {"Server"}, {"web"}).made_by(made) is makes


@pytest.mark.parametrize(
    "source",
    [
        "app = Web()\napp.get('/')",
        "def add(app: Web): app.get('/')",
        "def add(app: 'Web | None' = None): app.get('/')",
        "def add(app: Web):\n    @app.get('/')\n    def page(): ...",
        "def add(app: Web):\n    def later(): app.get('/')",
        "async def add():\n    async with Web() as app: app.get('/')",
        "async def add(): (await made()).get('/')\nasync def made() -> Web: ...",
        "def add(apps: list[Web]):\n    for app in apps: app.get('/')",
        "def add(apps: dict[str, Web]): apps['a'].get('/')",
        "def add(first: Web, other):\n    app = first if other else None\n    app.get('/')",
        "class Holder:\n    app: Web\ndef add(holder): holder.app.get('/')",
        "class Holder:\n    def __init__(self): self.kept = Web()\n    def add(self): self.kept.get('/')",
        "given().get('/')",
        "from b import shared\nshared.get('/')",
        "start(Web().get)",
    ],
)
def test_a_receiver_is_known_by_what_binds_it(tmp_path: Path, source: str) -> None:
    modules = _modules(tmp_path, a=f"from web import Web\n{source}\n", b="from web import Web\nshared = Web()\n")
    apps = Instances(modules, library_classes(modules, {"Web"}, {"web"}), {"given"})
    assert [method for call in source_calls(modules) for method in apps.called_on(call, {"get"})] == ["get"]


@pytest.mark.parametrize(
    "source",
    [
        "def read(values: dict[str, int]): values.get('a')",
        "values = {}\nvalues.get('a')",
        "app = Web()\ndef read(app: dict): app.get('a')",
        "@dataclass\nclass Web2: ...\nWeb2().get('a')",
        "app = app\napp.get('a')",
        "def read(app: Literal['no such: name']): app.get('a')",
    ],
)
def test_a_receiver_bound_to_something_else_is_none(tmp_path: Path, source: str) -> None:
    modules = _modules(tmp_path, a=f"from web import Web\n{source}\n")
    apps = Instances(modules, library_classes(modules, {"Web"}, {"web"}))
    assert [method for call in source_calls(modules) for method in apps.called_on(call, {"get"})] == []


def test_a_class_of_the_tree_named_as_the_library_s_is_not_it(tmp_path: Path) -> None:
    modules = _modules(tmp_path, a="class Web: ...\nWeb()\n")
    [call] = source_calls(modules)
    assert not library_classes(modules, {"Web"}, {"web"}).made_by(call)
    assert isinstance(call.node.func, ast.Name)
