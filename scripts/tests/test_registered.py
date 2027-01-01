"""Which definitions a registering decorator binds."""

from __future__ import annotations

import ast

import pytest

from _whole_repo_checks.registered import is_registered


@pytest.mark.parametrize(
    ("source", "registered"),
    [
        ("@app.command()\ndef f(): ...", True),
        ("@keys_app.command('list', help='a.b')\ndef f(): ...", True),
        ("@tai42_app.tools.tool\nasync def f(): ...", True),
        ("@operation(summary='a')\nasync def f(): ...", True),
        ("@celery_app.task(name='a')\ndef f(): ...", True),
        ("@click.command('a')\n@click.option('--b')\ndef f(): ...", True),
        ("@top_app.callback()\ndef f(): ...", True),
        ("@computed_field\n@property\ndef f(self): ...", True),
        # A decorator read off what a call gives has no name to list.
        ("@http_surface().custom_route('/a')\nasync def f(): ...", False),
        ("@contextmanager\ndef f(): ...", False),
        ("@functools.cache\ndef f(): ...", False),
        ("def f(): ...", False),
        ("@dataclass\nclass A: ...", False),
        ("a = 1", False),
    ],
)
def test_a_definition_is_registered_by_its_decorator(source: str, registered: bool) -> None:
    [node] = ast.parse(source).body
    assert is_registered(node) is registered
