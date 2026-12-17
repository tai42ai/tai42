"""Every ``tai42_skeleton`` module imports on its own as the first skeleton import of a process.

The package promises that a subpackage imports on its own ("Import the subpackage
you need"). An in-process import proves nothing once any earlier test has
imported the app, so the check runs in a fresh interpreter
(:mod:`isolated_import_driver`) that imports each module first in its own forked
child; a module that registers on the app at import is imported again with a
stand-in app bound, and must then import completely. That costs minutes of CPU, so
the module runs only with ``TAI42_SKELETON_MODULE_ISOLATION=1`` set; selected without it, the test fails
naming the variable.
"""

from __future__ import annotations

import json
import os

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from ._isolated_import_run import run_isolated_import_driver
from .isolated_import_driver import DEFAULT_BIND_TIMEOUT_SECONDS, DEFAULT_IMPORT_TIMEOUT_SECONDS

_MODULE_ISOLATION_ENV = "TAI42_SKELETON_MODULE_ISOLATION"

pytestmark = [pytest.mark.module_isolation, pytest.mark.usefixtures("module_isolation_opted_in")]


@pytest.fixture
def module_isolation_opted_in() -> None:
    """Fail the calling test, naming ``TAI42_SKELETON_MODULE_ISOLATION``, unless it opts in to minutes of CPU."""
    if os.environ.get(_MODULE_ISOLATION_ENV) not in ("1", "true", "True"):
        pytest.fail(
            f"{_MODULE_ISOLATION_ENV}=1 is not set: importing every skeleton module in a fresh process takes minutes "
            f"of CPU, so this test runs on its own (`{_MODULE_ISOLATION_ENV}=1 pytest -m module_isolation`, "
            "CONTRIBUTING.md); deselect it with -m 'not module_isolation'",
            pytrace=False,
        )


# The driver's own work, every module imported with nothing imported before it: 802 s at most on four
# cores of a 20-core host; twice that, rounded up to whole minutes.
_DRIVER_WORK_BOUND_S = 1620.0

# Above every bound of the driver's own, so the driver names a module whose import never ends: one such
# module costs two import bounds and a child's start one bind bound, on top of the driver's own work.
_DRIVER_BOUND_S = 2 * DEFAULT_IMPORT_TIMEOUT_SECONDS + DEFAULT_BIND_TIMEOUT_SECONDS + _DRIVER_WORK_BOUND_S


@pytest.mark.timeout(_DRIVER_BOUND_S + WAIT_TIMEOUT_S)
def test_every_skeleton_module_imports_on_its_own_in_a_fresh_interpreter() -> None:
    result = run_isolated_import_driver([], bound_s=_DRIVER_BOUND_S)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["checked"] > 0
    failures = report["failures"]
    assert not failures, "\n\n".join(f"{name}:\n{error}" for name, error in sorted(failures.items()))
