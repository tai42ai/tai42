"""The root conftest's selection: a whole-repo session leaves out each test that needs its member's own
package-scoped install, names it with its reason in the session summary, and refuses the marker outside
every workspace member. It lifts the network block for the members whose own options leave the network open."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

pytest_plugins = ("pytester",)

_ROOT_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"

_WORKSPACE = """
[tool.uv.workspace]
members = ["packages/*"]

[tool.pytest.ini_options]
addopts = ["--import-mode=importlib"]
"""

_MEMBER = """
[project]
name = "acme-alpha"

[tool.pytest.ini_options]
markers = ["scoped_install: needs its own install", "slow: takes long"]
"""

_MEMBER_TESTS = """
import pytest

@pytest.mark.scoped_install
def test_scoped():
    raise AssertionError("ran in the whole-repo session")

@pytest.mark.slow
@pytest.mark.scoped_install
def test_slow_scoped():
    raise AssertionError("ran in the whole-repo session")

def test_unscoped():
    pass
"""

_HEADING = "*needs a package-scoped install, left out of this whole-repo session*"


@pytest.fixture
def workspace(pytester: pytest.Pytester) -> pytest.Pytester:
    """A one-member workspace whose root conftest is a copy of this repo's."""
    shutil.copy(_ROOT_CONFTEST, pytester.path / "conftest.py")
    (pytester.path / "pyproject.toml").write_text(_WORKSPACE)
    member = pytester.path / "packages" / "alpha"
    (member / "tests").mkdir(parents=True)
    (member / "pyproject.toml").write_text(_MEMBER)
    (member / "tests" / "test_alpha.py").write_text(_MEMBER_TESTS)
    return pytester


def test_a_scoped_install_test_is_left_out_and_named_with_its_reason(workspace: pytest.Pytester) -> None:
    result = workspace.runpytest_subprocess()

    result.assert_outcomes(passed=1, deselected=2)
    reason = "needs the package-scoped install of acme-alpha (uv sync --locked --package acme-alpha, *"
    result.stdout.fnmatch_lines(
        [
            _HEADING,
            f"packages/alpha/tests/test_alpha.py::test_scoped: {reason}",
            f"packages/alpha/tests/test_alpha.py::test_slow_scoped: {reason}",
        ]
    )


def test_a_test_another_selection_removed_is_not_named(workspace: pytest.Pytester) -> None:
    result = workspace.runpytest_subprocess("-m", "not slow")

    result.assert_outcomes(passed=1, deselected=2)
    result.stdout.fnmatch_lines([_HEADING, "*::test_scoped: *"])
    result.stdout.no_fnmatch_line("*::test_slow_scoped*")


def test_a_session_that_leaves_nothing_out_prints_no_section(workspace: pytest.Pytester) -> None:
    result = workspace.runpytest_subprocess("-k", "unscoped")

    result.assert_outcomes(passed=1, deselected=2)
    result.stdout.no_fnmatch_line(_HEADING)


def test_the_marker_outside_every_member_is_a_usage_error(workspace: pytest.Pytester) -> None:
    (workspace.path / "tests").mkdir()
    (workspace.path / "tests" / "test_root.py").write_text(
        "import pytest\n\n@pytest.mark.scoped_install\ndef test_root():\n    pass\n"
    )

    result = workspace.runpytest_subprocess()

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(
        ["*tests/test_root.py::test_root: scoped_install marks a test outside every workspace member"]
    )


def test_only_a_member_that_leaves_the_network_open_has_the_block_lifted(workspace: pytest.Pytester) -> None:
    blocking = workspace.path / "packages" / "beta"
    (blocking / "tests").mkdir(parents=True)
    (blocking / "pyproject.toml").write_text(
        '[project]\nname = "acme-beta"\n\n[tool.pytest.ini_options]\naddopts = ["--disable-socket"]\n'
    )
    (workspace.path / "tests").mkdir()
    for tests in (blocking / "tests", workspace.path / "tests"):
        (tests / "test_blocked.py").write_text("def test_blocked():\n    pass\n")

    result = workspace.runpytest_subprocess("-v", "-m", "enable_socket", "-k", "unscoped or blocked")

    result.assert_outcomes(passed=1, deselected=4)
    result.stdout.fnmatch_lines(["packages/alpha/tests/test_alpha.py::test_unscoped PASSED*"])
