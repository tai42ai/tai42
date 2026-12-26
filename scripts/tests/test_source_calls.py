"""The calls read from the source of small made-up modules."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from _whole_repo_checks.shipped import ShippedPackage
from _whole_repo_checks.source_calls import SourceModule, names_used, source_calls, source_functions, source_modules

_SOURCE = """
from web import Route as Path
import web.apps as apps

@register(Path("/a"))
def outer(value=default(), *, more=later()):
    def inner():
        apps.App().mount(helper())
    return inner

class Surface:
    limit = Path("/b")

    def add(self):
        from late import thing
        thing()
"""


def _module(tmp_path: Path, source: str) -> SourceModule:
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")
    [module] = source_modules(tmp_path, [ShippedPackage("sample", Path(), {"sample": Path("sample.py")})])
    return module


def test_each_call_names_what_it_calls_and_the_function_it_stands_in(tmp_path: Path) -> None:
    calls = source_calls([_module(tmp_path, _SOURCE)])
    assert [(call.door, call.receiver, call.name) for call in calls] == [
        ("sample", "", "register"),
        ("sample", "web", "Route"),
        ("sample", "", "default"),
        ("sample", "", "later"),
        ("sample.outer.inner", "web.apps.App()", "mount"),
        ("sample.outer.inner", "web.apps", "App"),
        ("sample.outer.inner", "", "helper"),
        ("sample.Surface", "web", "Route"),
        ("sample.Surface.add", "late", "thing"),
    ]
    assert calls[1].place == "sample.py:5"
    assert isinstance(calls[4].scope, ast.FunctionDef)
    assert calls[4].scope.name == "inner"
    assert [getattr(node, "name", "") for node in calls[4].around] == ["", "outer", "inner"]


def test_names_are_followed_through_the_functions_of_the_module(tmp_path: Path) -> None:
    module = _module(
        tmp_path,
        "def build(): return stack()\ndef stack(): return [Limit, build]\ndef other(): return Audit\n",
    )
    assert names_used(module, [ast.parse("self.build(path)")]) == {"self", "build", "path", "stack", "Limit"}


def test_a_method_is_used_where_it_is_called_or_handed_over(tmp_path: Path) -> None:
    calls = source_calls([_module(tmp_path, "a.serve()\nstart(b.serve)\nstart(target=c.serve)\nserve()\n")])
    assert [[ast.unparse(method) for method in call.methods({"serve"})] for call in calls] == [
        ["a.serve"],
        ["b.serve"],
        ["c.serve"],
        [],
    ]


def test_a_name_read_from_a_library_is_told_from_one_of_the_tree(tmp_path: Path) -> None:
    module = _module(tmp_path, "import asyncio\nfrom tai42_sample import server\nlocal = 1\n")
    read = {
        name: module.reads_a_library(ast.parse(name, mode="eval").body)
        for name in ("asyncio.run", "server.run", "local.run")
    }
    assert read == {"asyncio.run": True, "server.run": False, "local.run": False}


def test_every_function_is_named_with_whether_it_is_a_method(tmp_path: Path) -> None:
    module = _module(
        tmp_path,
        "def run():\n def inner(): ...\nif run:\n async def late(): ...\n"
        "class Door:\n if Door:\n  def shut_late(self): ...\n def open(self):\n  def inner(): ...\n"
        " class In:\n  def shut(self): ...\n",
    )
    functions = list(source_functions([module]))
    assert {function.name.removeprefix(f"{module.name}."): function.is_method for function in functions} == {
        "run": False,
        "run.inner": False,
        "late": False,
        "Door.shut_late": True,
        "Door.open": True,
        "Door.open.inner": False,
        "Door.In.shut": True,
    }
    assert all(function.name.endswith(f".{function.node.name}") for function in functions)


def test_every_function_stands_in_itself(tmp_path: Path) -> None:
    module = _module(tmp_path, "class Door:\n def open(self):\n  def inner(): ...\n")
    opened, inner = source_functions([module])
    assert (opened.module, opened.function, opened.owner) == (module, "Door.open", "Door")
    assert opened.around == (module.tree, opened.node)
    assert (inner.module, inner.function, inner.owner) == (module, "Door.open.inner", "Door")
    assert inner.around == (module.tree, opened.node, inner.node)
    assert (opened.is_method, inner.is_method) == (True, False)


def test_no_module_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no module to read"):
        source_modules(tmp_path, [])
