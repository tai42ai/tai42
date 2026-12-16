"""The isolation driver reports every module's failure, however long its error is."""

from __future__ import annotations

import fcntl
import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking

from ._isolated_import_run import IsolatedImportDriverOverrunError, run_isolated_import_driver

# Past every driver run here, whose own bounds are a few seconds, and under the suite's per-test timeout,
# so a run that outlives it fails named, its processes ended.
_RUN_BOUND_S = 1.5 * WAIT_TIMEOUT_S

# Larger than a Linux pipe buffer (64 KiB), so the child cannot hand the whole report over in one write.
_OVERSIZED_MESSAGE_LENGTH = 200_000


def _run(src: Path, package: str, *options: str) -> subprocess.CompletedProcess[str]:
    return run_isolated_import_driver(["--package", package, "--path", str(src), *options], bound_s=_RUN_BOUND_S)


def _run_driver(src: Path, package: str) -> dict[str, object]:
    result = _run(src, package)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_a_module_whose_import_error_exceeds_the_pipe_buffer_is_reported_whole(tmp_path: Path) -> None:
    package = tmp_path / "isolation_probe_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "fine.py").write_text("VALUE = 1\n")
    (package / "loud.py").write_text(f"raise RuntimeError('x' * {_OVERSIZED_MESSAGE_LENGTH})\n")
    for index in range(40):
        (package / f"loud_{index}.py").write_text(f"raise RuntimeError('y' * {_OVERSIZED_MESSAGE_LENGTH})\n")

    report = _run_driver(tmp_path, "isolation_probe_pkg")

    failures = report["failures"]
    assert isinstance(failures, dict)
    assert report["checked"] == 43
    assert sorted(failures) == sorted(
        ["isolation_probe_pkg.loud", *(f"isolation_probe_pkg.loud_{index}" for index in range(40))]
    )
    assert "x" * _OVERSIZED_MESSAGE_LENGTH in failures["isolation_probe_pkg.loud"]
    assert "y" * _OVERSIZED_MESSAGE_LENGTH in failures["isolation_probe_pkg.loud_39"]


def test_a_package_whose_modules_all_import_reports_no_failure(tmp_path: Path) -> None:
    package = tmp_path / "isolation_clean_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("from isolation_clean_pkg.leaf import VALUE\n")
    (package / "leaf.py").write_text("VALUE = 1\n")

    report = _run_driver(tmp_path, "isolation_clean_pkg")

    assert report == {"checked": 2, "registering": 0, "failures": {}}


def test_a_module_whose_import_never_finishes_fails_named_once_its_bound_runs_out(tmp_path: Path) -> None:
    package = tmp_path / "isolation_hang_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "fine.py").write_text("VALUE = 1\n")
    (package / "hangs.py").write_text("import time\n\ntime.sleep(10**6)\n")

    result = _run(tmp_path, "isolation_hang_pkg", "--import-timeout", "10")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["checked"] == 3
    assert report["failures"] == {
        "isolation_hang_pkg.hangs": "the import of isolation_hang_pkg.hangs did not finish within 10 s"
    }


def test_a_hanging_module_that_fifty_modules_import_costs_two_bounds_and_is_named_once(tmp_path: Path) -> None:
    package = tmp_path / "isolation_shared_hang_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "base.py").write_text("import time\n\ntime.sleep(10**6)\n")
    importers = [f"m{index:02d}" for index in range(1, 51)]
    for importer in importers:
        (package / f"{importer}.py").write_text("from isolation_shared_hang_pkg import base\n")

    result = _run(tmp_path, "isolation_shared_hang_pkg", "--import-timeout", "10")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    failures = report["failures"]
    assert report["checked"] == 52
    assert failures["isolation_shared_hang_pkg.base"] == (
        "the import of isolation_shared_hang_pkg.base did not finish within 10 s"
    )
    for importer in importers:
        assert failures[f"isolation_shared_hang_pkg.{importer}"] == (
            f"isolation_shared_hang_pkg.{importer} imports isolation_shared_hang_pkg.base, "
            "whose import did not finish within 10 s"
        )
    assert len(failures) == 51


def test_a_hanging_import_that_catches_exception_is_still_cut_off_and_named(tmp_path: Path) -> None:
    package = tmp_path / "isolation_catching_hang_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "fine.py").write_text("VALUE = 1\n")
    (package / "hangs.py").write_text(
        "import time\n\nwhile True:\n    try:\n        time.sleep(10**6)\n    except Exception:\n        pass\n"
    )

    result = _run(tmp_path, "isolation_catching_hang_pkg", "--import-timeout", "10")

    assert result.returncode == 0, result.stderr
    expected = "the import of isolation_catching_hang_pkg.hangs did not finish within 10 s"
    assert json.loads(result.stdout)["failures"] == {"isolation_catching_hang_pkg.hangs": expected}


def test_a_hanging_module_outside_the_package_is_named_and_refused_to_its_importers(tmp_path: Path) -> None:
    (tmp_path / "isolation_outside_hang.py").write_text("import time\n\ntime.sleep(10**6)\n")
    package = tmp_path / "isolation_dephang_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    importers = [f"m{index:02d}" for index in range(1, 21)]
    for importer in importers:
        (package / f"{importer}.py").write_text("import isolation_outside_hang\n")

    result = _run(tmp_path, "isolation_dephang_pkg", "--import-timeout", "5")

    assert result.returncode == 0, result.stderr
    failures = json.loads(result.stdout)["failures"]
    refused = "imports isolation_outside_hang, whose import did not finish within 5 s"
    assert failures == {
        "isolation_outside_hang": "the import of isolation_outside_hang did not finish within 5 s",
        **{f"isolation_dephang_pkg.{name}": f"isolation_dephang_pkg.{name} {refused}" for name in importers},
    }


def test_an_importer_that_catches_the_refused_import_still_fails_as_importing_it(tmp_path: Path) -> None:
    package = tmp_path / "isolation_catchimp_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "base.py").write_text("import time\n\ntime.sleep(10**6)\n")
    (package / "plain.py").write_text("from isolation_catchimp_pkg import base\n")
    (package / "optional.py").write_text(
        "try:\n    from isolation_catchimp_pkg import base\nexcept ImportError:\n    base = None\n"
    )

    result = _run(tmp_path, "isolation_catchimp_pkg", "--import-timeout", "5")

    assert result.returncode == 0, result.stderr
    refused = "imports isolation_catchimp_pkg.base, whose import did not finish within 5 s"
    assert json.loads(result.stdout)["failures"] == {
        "isolation_catchimp_pkg.base": "the import of isolation_catchimp_pkg.base did not finish within 5 s",
        "isolation_catchimp_pkg.plain": f"isolation_catchimp_pkg.plain {refused}",
        "isolation_catchimp_pkg.optional": f"isolation_catchimp_pkg.optional {refused}",
    }


def test_a_module_whose_dependency_catches_the_refused_import_still_fails_as_importing_it(tmp_path: Path) -> None:
    (tmp_path / "isolation_reg_outhang.py").write_text("import time\n\ntime.sleep(10**6)\n")
    (tmp_path / "isolation_reg_wrapdep.py").write_text(
        "try:\n    import isolation_reg_outhang\nexcept Exception:\n    isolation_reg_outhang = None\n"
    )
    package = tmp_path / "isolation_reg_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "fine.py").write_text("X = 1\n")
    (package / "m.py").write_text("import isolation_reg_wrapdep\n")

    result = _run(tmp_path, "isolation_reg_pkg", "--import-timeout", "5")

    assert result.returncode == 0, result.stderr
    refused = "imports isolation_reg_outhang, whose import did not finish within 5 s"
    assert json.loads(result.stdout)["failures"] == {
        "isolation_reg_outhang": "the import of isolation_reg_outhang did not finish within 5 s",
        "isolation_reg_pkg.m": f"isolation_reg_pkg.m {refused}",
    }


def test_a_dependency_a_call_configures_before_loading_its_backend_is_judged_with_that_call(tmp_path: Path) -> None:
    (tmp_path / "isolation_cfg_lib").mkdir()
    (tmp_path / "isolation_cfg_lib" / "__init__.py").write_text(
        "import importlib\n\nMODE = 'default'\n\n\ndef use(mode):\n    global MODE\n    MODE = mode\n"
        "    return importlib.import_module('isolation_cfg_lib.backend')\n"
    )
    (tmp_path / "isolation_cfg_lib" / "backend.py").write_text(
        "import isolation_cfg_lib\n\nCHOSEN = isolation_cfg_lib.MODE\n"
    )
    package = tmp_path / "isolation_cfg_pkg"
    package.mkdir()
    (package / "__init__.py").write_text(
        "import isolation_cfg_lib\n\nif isolation_cfg_lib.use('x').CHOSEN != 'x':\n"
        "    raise RuntimeError('the backend was configured before use() chose it')\n"
    )

    assert _run_driver(tmp_path, "isolation_cfg_pkg") == {"checked": 1, "registering": 0, "failures": {}}


def test_a_module_that_fails_alone_fails_even_when_a_sibling_imports_what_it_lacks(tmp_path: Path) -> None:
    (tmp_path / "isolation_sib_lib").mkdir()
    (tmp_path / "isolation_sib_lib" / "__init__.py").write_text("")
    (tmp_path / "isolation_sib_lib" / "sub.py").write_text("VALUE = 1\n")
    package = tmp_path / "isolation_sib_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "lacks.py").write_text("import isolation_sib_lib\n\nX = isolation_sib_lib.sub.VALUE\n")
    (package / "loads.py").write_text("import isolation_sib_lib.sub\n")

    report = _run_driver(tmp_path, "isolation_sib_pkg")

    failures = report["failures"]
    assert isinstance(failures, dict)
    assert sorted(failures) == ["isolation_sib_pkg.lacks"]
    assert "AttributeError: module 'isolation_sib_lib' has no attribute 'sub'" in failures["isolation_sib_pkg.lacks"]


def test_a_module_whose_dependency_registers_on_the_app_at_import_is_judged_with_the_stand_in_app(
    tmp_path: Path,
) -> None:
    (tmp_path / "isolation_regdep.py").write_text(
        "from tai42_contract.app import tai42_app\n\ntai42_app.register_something('x')\n"
    )
    package = tmp_path / "isolation_regdep_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "uses.py").write_text("import isolation_regdep\n")

    assert _run_driver(tmp_path, "isolation_regdep_pkg") == {"checked": 2, "registering": 1, "failures": {}}


def test_a_module_a_finder_ahead_of_every_other_serves_runs_its_whole_body_first(tmp_path: Path) -> None:
    (tmp_path / "isolation_front_state.py").write_text("ok = False\n")
    (tmp_path / "isolation_front_needs.py").write_text(
        "import isolation_front_state\n\nassert isolation_front_state.ok, 'the served body did not run first'\n"
    )
    (tmp_path / "isolation_front_installer.py").write_text(
        "import importlib.abc\nimport importlib.util\nimport sys\n\n\n"
        "class _Loader(importlib.abc.Loader):\n"
        "    def create_module(self, spec):\n        return None\n\n"
        "    def exec_module(self, module):\n"
        "        exec('import isolation_front_state\\nisolation_front_state.ok = True\\n"
        "import isolation_front_needs\\n', module.__dict__)\n\n\n"
        "class _Finder(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name == 'isolation_front_served':\n"
        "            return importlib.util.spec_from_loader(name, _Loader())\n"
        "        return None\n\n\n"
        "sys.meta_path.insert(0, _Finder())\n"
    )
    package = tmp_path / "isolation_front_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import isolation_front_installer\nimport isolation_front_served\n")

    assert _run_driver(tmp_path, "isolation_front_pkg") == {"checked": 1, "registering": 0, "failures": {}}


def test_a_stand_in_binding_that_outlives_its_bound_fails_naming_the_binding(tmp_path: Path) -> None:
    package = tmp_path / "isolation_bind_bound_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")

    result = _run(tmp_path, "isolation_bind_bound_pkg", "--bind-timeout", "0.001")

    assert result.returncode != 0
    assert "the stand-in binding in the hang probe did not finish within 0 s" in result.stderr


# The driver reaches a package module's import in about 0.6 s at load 10; fifteen times that still
# sees the hanging module's process forked before the bound.
_OVERRUN_BOUND_S = 10.0


_HANGING_ARGUMENTS = ["--package", "isolation_overrun_pkg", "--import-timeout", "3600"]


def _write_hanging_package(src: Path) -> tuple[Path, Path]:
    """Write a package whose module holds a lock, marks itself ready, then hangs; answer the lock and the mark.

    The kernel releases a process's lock when it exits, before anything reaps it, so a free lock proves the
    hanging process ended on any host.
    """
    lock, ready = src / "hanging.lock", src / "hanging.ready"
    package = src / "isolation_overrun_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "hangs.py").write_text(
        f"import fcntl\nimport time\n\nlock = open({str(lock)!r}, 'w')\nfcntl.flock(lock, fcntl.LOCK_EX)\n"
        f"open({str(ready)!r}, 'w').close()\ntime.sleep(10**6)\n"
    )
    return lock, ready


def _held(lock: Path) -> bool:
    with lock.open() as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def test_a_driver_run_past_its_bound_fails_naming_it_and_leaves_no_process_of_it_running(tmp_path: Path) -> None:
    lock, ready = _write_hanging_package(tmp_path)

    with pytest.raises(IsolatedImportDriverOverrunError, match="ran past its 10 s bound"):
        run_isolated_import_driver([*_HANGING_ARGUMENTS, "--path", str(tmp_path)], bound_s=_OVERRUN_BOUND_S)

    assert ready.exists()
    poll_until_blocking(lambda: not _held(lock))


# Runs the driver as a test does, from a process of its own that a signal can end.
_SIGNALLED_RUN = """
import sys

sys.path.insert(0, sys.argv[1])
from _isolated_import_run import run_isolated_import_driver

run_isolated_import_driver(sys.argv[2:], bound_s=3600)
"""


def test_a_sigterm_to_the_process_running_the_driver_ends_the_driver_with_it(tmp_path: Path) -> None:
    lock, ready = _write_hanging_package(tmp_path)
    command = [sys.executable, "-c", _SIGNALLED_RUN, str(Path(__file__).parent), *_HANGING_ARGUMENTS]
    # In this test's process group, so a SIGTERM to that group reaches it too and it ends the driver's group.
    with subprocess.Popen([*command, "--path", str(tmp_path)]) as test_process:
        try:
            poll_until_blocking(ready.exists)
            test_process.send_signal(signal.SIGTERM)
            assert test_process.wait(timeout=WAIT_TIMEOUT_S) == -signal.SIGTERM
        finally:
            # A SIGTERM, which the run relays to the driver's group; a SIGKILL would leave that group running.
            test_process.terminate()
            try:
                test_process.wait(timeout=WAIT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                test_process.kill()
                raise

    poll_until_blocking(lambda: not _held(lock))
