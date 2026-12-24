"""What the imports of a module bind, and how an expression reads as a dotted name."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from _whole_repo_checks.dotted_names import (
    absolute_name,
    dotted_name,
    enclosing_names,
    imported_modules,
    imported_names,
    last_name,
)

_SOURCE = """
import web.apps
import web.apps as apps
from web import Route as Path
from . import near
from ..up import far

def late():
    from web import inner
"""


def test_each_import_binds_a_name_to_its_dotted_name() -> None:
    assert imported_names(ast.parse(_SOURCE)) == {
        "web": "web",
        "apps": "web.apps",
        "Path": "web.Route",
        "near": ".near",
        "far": "..up.far",
        "inner": "web.inner",
    }


def test_an_import_statement_names_modules_and_a_from_import_does_not() -> None:
    assert imported_modules(ast.parse(_SOURCE)) == {"web", "web.apps"}


@pytest.mark.parametrize(
    ("dotted", "path", "absolute"),
    [
        ("web.Route", "pkg/part.py", "web.Route"),
        (".near", "pkg/part.py", "pkg.near"),
        (".near", "pkg/part/__init__.py", "pkg.part.near"),
        ("..up.far", "pkg/part/__init__.py", "pkg.up.far"),
    ],
)
def test_a_relative_name_is_read_from_the_package_its_module_stands_in(dotted: str, path: str, absolute: str) -> None:
    assert absolute_name(dotted, "pkg.part", Path(path)) == absolute


@pytest.mark.parametrize("module", ["part", "pkg.part"])
def test_a_relative_name_above_the_top_package_is_refused_with_its_file(module: str) -> None:
    with pytest.raises(ValueError, match=r"src/part\.py: the import \.\.far leads out of its package"):
        absolute_name("..far", module, Path("src/part.py"))


@pytest.mark.parametrize(
    ("text", "dotted"),
    [
        ("Path", "web.Route"),
        ("Path('/a').mount", "web.Route().mount"),
        ("Path[int]", "web.Route"),
        ("own.name", "own.name"),
        ("(a or b).name", "?.name"),
    ],
)
def test_an_expression_reads_as_a_dotted_name(text: str, dotted: str) -> None:
    assert dotted_name(ast.parse(text, mode="eval").body, {"Path": "web.Route"}) == dotted
    assert last_name(dotted) == dotted.split(".")[-1]


def test_the_names_a_dotted_name_stands_under_are_given_from_the_nearest_out() -> None:
    assert [*enclosing_names("pkg.part.run")] == ["pkg.part.run", "pkg.part", "pkg"]
