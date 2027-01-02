"""Harness self-test for the e2e target's selection: against a target, the plugin leaves out
of the run each test the target cannot serve and states once, per reason, how many."""

from __future__ import annotations

from xml.etree import ElementTree

import pytest

from .conftest import TARGET_KEY

pytest_plugins = ("pytester",)

# Pure harness self-test: it drives a stand-in target, never a stack of the product.
pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

_SUITE = """
import pytest

@pytest.mark.needs("kind:storage", "kind:channels:web")
def test_met():
    pass

@pytest.mark.needs("mutable")
def test_unprovided_one():
    pass

@pytest.mark.needs("kind:config", "mutable")
def test_unprovided_two():
    pass

@pytest.mark.needs("process")
def test_built_only():
    pass

def test_undeclared():
    pass
"""


@pytest.fixture
def against_target(target_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """The stand-in target named in ``TAI_E2E_TARGET``, its key in the environment."""
    monkeypatch.setenv("TAI_E2E_TARGET", target_url)
    monkeypatch.setenv("TAI_E2E_KEY", TARGET_KEY)
    return target_url


def test_tests_the_target_cannot_serve_are_left_out(pytester: pytest.Pytester, against_target: str) -> None:
    pytester.makepyfile(test_inner=_SUITE)
    junit = pytester.path / "junit.xml"
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", f"--junitxml={junit}")

    result.assert_outcomes(passed=1, deselected=4)
    assert result.ret == pytest.ExitCode.OK
    suite = ElementTree.parse(junit).getroot().find("testsuite")  # noqa: S314 - written by the pytest run a few lines above
    assert suite is not None
    assert (suite.get("tests"), suite.get("skipped")) == ("1", "0")
    assert [case.get("name") for case in suite.iter("testcase")] == ["test_met"]
    result.stdout.fnmatch_lines(
        [
            f"*left out of the run against the e2e target {against_target}*",
            "1 test: needs process (*): only a stack this run builds has it",
            "1 test: no needs declared: built-stack only",
            "2 tests: target does not provide mutable (*)",
        ]
    )


_MARKED_SUITE = """
import pytest

@pytest.mark.needs("kind:storage")
def test_met():
    pass

@pytest.mark.needs("process")
def test_built_only():
    pass

@pytest.mark.slow
@pytest.mark.needs("mutable")
def test_unprovided_and_slow():
    pass

@pytest.mark.slow
@pytest.mark.needs("kind:storage")
def test_met_and_slow():
    pass
"""


def test_the_count_is_of_the_runs_own_selection(pytester: pytest.Pytester, against_target: str) -> None:
    pytester.makeini("[pytest]\nmarkers =\n    slow: a test the run's own -m leaves out\n")
    pytester.makepyfile(test_inner=_MARKED_SUITE)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-m", "not slow")

    result.assert_outcomes(passed=1, deselected=3)
    result.stdout.fnmatch_lines(
        [
            f"*left out of the run against the e2e target {against_target}*",
            "1 test: needs process (*): only a stack this run builds has it",
        ]
    )
    result.stdout.no_fnmatch_line("*mutable*")


@pytest.mark.usefixtures("against_target")
def test_an_unknown_need_fails_collection_where_the_runs_own_selection_leaves_it_out(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\nmarkers =\n    slow: a test the run's own -m leaves out\n")
    pytester.makepyfile(
        test_inner='import pytest\n\n@pytest.mark.slow\n@pytest.mark.needs("bogus")\ndef test_unknown():\n    pass\n'
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-m", "not slow")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*test_inner.py::test_unknown: unknown need(s) bogus*"])


def test_a_selection_the_target_empties_exits_no_tests(pytester: pytest.Pytester, against_target: str) -> None:
    pytester.makepyfile(test_inner='import pytest\n\n@pytest.mark.needs("process")\ndef test_built_only():\n    pass\n')
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(deselected=1)
    assert result.ret == pytest.ExitCode.NO_TESTS_COLLECTED


@pytest.mark.usefixtures("against_target")
def test_unknown_need_fails_collection_against_a_target(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner='import pytest\n\n@pytest.mark.needs("bogus")\ndef test_unknown():\n    pass\n')
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*test_inner.py::test_unknown: unknown need(s) bogus*"])


def test_without_a_target_every_test_runs(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_E2E_TARGET", raising=False)
    pytester.makepyfile(test_inner=_SUITE)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=5)
    result.stdout.no_fnmatch_line("*left out*")
