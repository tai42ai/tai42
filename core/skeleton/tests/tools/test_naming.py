"""The served-name rules live in a leaf module a consumer imports without loading the binding engine."""

from __future__ import annotations

import subprocess
import sys

import pytest

from tai42_skeleton.tools.naming import (
    is_served_under,
    name_length_refusal,
    normalized_name,
    prefix_holder,
    toolkit_tool_name,
)


@pytest.mark.parametrize(
    ("prefix", "name", "served"),
    [
        ("acme_docs_a1", "getAccessibleThings", "acme_docs_a1__getaccessiblethings"),
        ("Acme-Docs", "list-things", "acme_docs__list_things"),
        ("acme", "acme_search", "acme__acme_search"),
        ("acme", "acme__search", "acme__acme__search"),
        ("acme", "acme", "acme__acme"),
    ],
    ids=["mixed-case", "dashes", "carries-the-title", "carries-the-join", "is-the-title"],
)
def test_a_served_name_is_its_prefix_the_join_and_the_servers_own_name(prefix: str, name: str, served: str):
    assert normalized_name(prefix, name) == served
    assert is_served_under(prefix, served)


@pytest.mark.parametrize("name", ["acme_search", "acme__", "acme__Search", "acme_mail__search", "search", "acme"])
def test_a_name_the_prefix_does_not_serve(name: str):
    assert not is_served_under("acme", name)


@pytest.mark.parametrize(
    ("toolkit", "name", "bound"),
    [
        ("srv", "Look-Up", "srv_look_up"),
        ("srv", "srv_tool", "srv_tool"),
        ("GitHub", "github_list_repos", "github_list_repos"),
        ("slack", "slacker", "slack_slacker"),
    ],
)
def test_a_toolkits_tool_carries_the_toolkits_name_once(toolkit: str, name: str, bound: str):
    assert toolkit_tool_name(toolkit, name) == bound


@pytest.mark.parametrize(
    ("name", "holder"),
    [
        ("acme__search", "connector acme"),
        ("acme__mail__search", "connector acme"),
        ("other__search", None),
        ("acme", None),
        ("acme_search", None),
    ],
)
def test_a_served_name_stands_under_the_holder_of_the_text_before_its_first_join(name: str, holder: str | None):
    assert prefix_holder(name, {"acme": "connector acme", "mail": "connector mail"}) == holder


def test_a_name_may_be_64_characters_long():
    assert name_length_refusal("a" * 64) is None
    assert name_length_refusal("a" * 65) == f"{'a' * 65} is longer than 64 characters"


def test_the_rule_imports_first_in_a_fresh_interpreter():
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "from tai42_skeleton.tools.naming import normalized_name; print(normalized_name('p', 'X'))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode, done.stdout.strip()) == (0, "p__x"), done.stderr
