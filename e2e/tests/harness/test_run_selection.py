"""Harness self-test for the run's own selection: a test declares the leg of a real seam it
is, the variants it runs on and the opt-in it needs; the plugin leaves out of the run each
test the run's settings do not select, states once per reason how many, and refuses a
declaration outside its vocabulary."""

from __future__ import annotations

from xml.etree import ElementTree

import pytest

pytest_plugins = ("pytester",)

# Pure harness self-test: it runs inner suites of no-op tests, never a stack of the product.
pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

_LEGS = """
import pytest

@pytest.mark.leg("mock", "marketplace-pypi")
def test_mock_leg():
    pass

@pytest.mark.leg("mock", "marketplace-pypi", "marketplace-github")
def test_mock_leg_of_two():
    pass

@pytest.mark.leg("real", "marketplace-pypi")
def test_real_leg():
    pass

@pytest.mark.leg("real", "marketplace-github")
def test_real_leg_unselected():
    pass

def test_no_leg():
    pass
"""

_CLOSEST = """
import pytest

pytestmark = pytest.mark.leg("mock", "marketplace-pypi")

def test_mock_by_its_module():
    pass

@pytest.mark.leg("real", "marketplace-pypi")
def test_real_over_its_module():
    pass
"""

_VARIANTS = """
import pytest

@pytest.mark.variants(reason="needs a leased broker", backend=("celery",))
def test_celery_only():
    pass

@pytest.mark.variants(reason="needs a leased broker", backend=("celery",))
def test_celery_only_too():
    pass

@pytest.mark.variants(reason="writes the redis provider's records", identity=("redis",))
def test_redis_identity():
    pass

@pytest.mark.parametrize(
    "pool",
    [
        pytest.param(
            pool,
            marks=pytest.mark.variants(
                reason=f"the backend runs no {pool} worker", backend=lambda b, pool=pool: pool in b.green_pool_workers()
            ),
        )
        for pool in ("gevent", "eventlet")
    ],
)
def test_pool(pool):
    pass
"""

_OPT_INS = """
import pytest

@pytest.mark.opt_in("pin_limitations", reason="the pinned limitation is opt-in")
def test_pinned():
    pass

@pytest.mark.opt_in("checkpoint_redis_url", reason="needs the checkpoint Redis")
def test_checkpoint():
    pass

def test_always():
    pass
"""


def _run_settings(monkeypatch: pytest.MonkeyPatch, **settings: str) -> None:
    """The run's settings: the named ones set, every other selecting one unset."""
    for name in (
        "TAI_E2E_REAL",
        "TAI_E2E_TARGET",
        "TAI_E2E_BACKEND",
        "TAI_E2E_IDENTITY",
        "TAI_E2E_PIN_LIMITATIONS",
        "TAI_E2E_CHECKPOINT_REDIS_URL",
        "MP_GITHUB_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)


def test_the_legs_a_real_selection_does_not_run_are_left_out(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_settings(monkeypatch, TAI_E2E_REAL="marketplace-pypi")
    pytester.makepyfile(test_inner=_LEGS)
    junit = pytester.path / "junit.xml"
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", f"--junitxml={junit}")

    result.assert_outcomes(passed=2, deselected=3)
    suite = ElementTree.parse(junit).getroot().find("testsuite")  # noqa: S314 - the report of this test's own run
    assert suite is not None
    assert (suite.get("tests"), suite.get("skipped")) == ("2", "0")
    assert [case.get("name") for case in suite.iter("testcase")] == ["test_real_leg", "test_no_leg"]
    result.stdout.fnmatch_lines(
        [
            "*= left out of the run =*",
            "2 tests: the mock leg of marketplace-pypi, which TAI_E2E_REAL runs real",
            "1 test: the real leg of marketplace-github, which TAI_E2E_REAL does not select",
        ]
    )


def test_with_no_real_selection_every_mock_leg_runs(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_settings(monkeypatch)
    pytester.makepyfile(test_inner=_LEGS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=3, deselected=2)
    result.stdout.fnmatch_lines(
        [
            "*= left out of the run =*",
            "1 test: the real leg of marketplace-github, which TAI_E2E_REAL does not select",
            "1 test: the real leg of marketplace-pypi, which TAI_E2E_REAL does not select",
        ]
    )


def test_the_closest_declaration_of_a_seam_decides_its_leg(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_settings(monkeypatch, TAI_E2E_REAL="marketplace-pypi")
    pytester.makepyfile(test_inner=_CLOSEST)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-v")

    result.assert_outcomes(passed=1, deselected=1)
    result.stdout.fnmatch_lines(["*test_real_over_its_module PASSED*"])


def test_a_test_is_left_out_on_a_variant_it_does_not_run_on(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_settings(monkeypatch, TAI_E2E_BACKEND="rq", TAI_E2E_IDENTITY="redis")
    pytester.makepyfile(test_inner=_VARIANTS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-v")

    result.assert_outcomes(passed=2, deselected=3)
    result.stdout.fnmatch_lines_random(["*test_redis_identity PASSED*", "*test_pool?gevent? PASSED*"])
    result.stdout.fnmatch_lines(
        [
            "*= left out of the run =*",
            "2 tests: needs a leased broker (TAI_E2E_BACKEND=rq)",
            "1 test: the backend runs no eventlet worker (TAI_E2E_BACKEND=rq)",
        ]
    )


def test_a_test_runs_on_the_variants_it_declares(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_settings(monkeypatch, TAI_E2E_BACKEND="celery", TAI_E2E_IDENTITY="fixture")
    pytester.makepyfile(test_inner=_VARIANTS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=4, deselected=1)
    result.stdout.fnmatch_lines(["1 test: writes the redis provider's records (TAI_E2E_IDENTITY=fixture)"])


def test_a_test_is_in_the_run_only_with_its_opt_in_set(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_settings(monkeypatch, TAI_E2E_PIN_LIMITATIONS="1")
    pytester.makepyfile(test_inner=_OPT_INS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-v")

    result.assert_outcomes(passed=2, deselected=1)
    result.stdout.fnmatch_lines_random(["*test_pinned PASSED*", "*test_always PASSED*"])
    result.stdout.fnmatch_lines(["1 test: needs the checkpoint Redis (TAI_E2E_CHECKPOINT_REDIS_URL unset)"])


def test_a_run_that_leaves_nothing_out_states_nothing(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_settings(monkeypatch, TAI_E2E_PIN_LIMITATIONS="1", TAI_E2E_CHECKPOINT_REDIS_URL="redis://127.0.0.1:9")
    pytester.makepyfile(test_inner=_OPT_INS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=3)
    assert "left out" not in result.stdout.str()


def test_the_count_is_of_the_runs_own_selection(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_settings(monkeypatch, TAI_E2E_REAL="marketplace-pypi")
    pytester.makepyfile(test_inner=_LEGS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-k", "not of_two")

    result.assert_outcomes(passed=2, deselected=3)
    result.stdout.fnmatch_lines(["1 test: the mock leg of marketplace-pypi, which TAI_E2E_REAL runs real"])


@pytest.mark.parametrize(
    ("declaration", "refusal"),
    [
        ('leg("mock", "pypi")', "unknown seam(s) pypi in leg; valid seams: *"),
        ('leg("fake", "stripe")', "a leg is 'mock' or 'real', not 'fake'"),
        ('leg("mock")', "leg names no seam"),
        ('variants(reason="r", backend=("huey",))', "unknown backend variant(s) huey; valid: arq, celery, rq"),
        ('variants(reason="r", queue=("a",))', "unknown variant axis queue; valid axes: backend, identity, storage"),
        ('variants(backend=("rq",))', "variants needs a reason"),
        ('variants(reason="r")', "variants names no axis"),
        ('opt_in("pin_limits", reason="r")', "unknown setting pin_limits in opt_in"),
        ('opt_in("memory")', "opt_in needs a reason"),
    ],
)
def test_a_declaration_outside_the_vocabulary_fails_collection(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, declaration: str, refusal: str
) -> None:
    _run_settings(monkeypatch)
    pytester.makepyfile(test_inner=f"import pytest\n\n@pytest.mark.{declaration}\ndef test_it():\n    pass\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"*test_inner.py::test_it: {refusal}"])
