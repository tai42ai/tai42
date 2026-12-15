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


def test_a_dependency_that_catches_the_refused_import_is_not_warmed_and_its_importer_fails(tmp_path: Path) -> None:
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


def test_a_module_a_dependency_makes_at_runtime_is_not_warmed_by_name(tmp_path: Path) -> None:
    # Made from a string and put in sys.modules by its maker, so no finder finds it by its name.
    (tmp_path / "isolation_rt_maker.py").write_text(
        "import importlib.util\nimport sys\n\n\nclass _StringLoader:\n"
        "    def create_module(self, spec):\n        return None\n\n"
        "    def exec_module(self, module):\n        exec('VALUE = 1', module.__dict__)\n\n\n"
        "spec = importlib.util.spec_from_loader('isolation_rt_made', _StringLoader())\n"
        "made = importlib.util.module_from_spec(spec)\nsys.modules[spec.name] = made\n"
        "spec.loader.exec_module(made)\n"
    )
    package = tmp_path / "isolation_rt_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import isolation_rt_maker\n")

    result = _run(tmp_path, "isolation_rt_pkg")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"checked": 1, "registering": 0, "failures": {}}


def test_a_submodule_of_a_package_a_dependency_makes_at_runtime_is_warmed_after_its_maker(tmp_path: Path) -> None:
    # The made package sorts before its maker, so only the order its maker's body ran in finds its submodule.
    (tmp_path / "isolation_anc_sources").mkdir()
    (tmp_path / "isolation_anc_sources" / "sub.py").write_text("VALUE = 1\n")
    (tmp_path / "isolation_anc_maker.py").write_text(
        "import importlib.util\nimport os\nimport sys\n\n"
        "spec = importlib.util.spec_from_loader('isolation_anc_built', loader=None, is_package=True)\n"
        "spec.submodule_search_locations = [os.path.join(os.path.dirname(__file__), 'isolation_anc_sources')]\n"
        "sys.modules[spec.name] = importlib.util.module_from_spec(spec)\n\n"
        "import isolation_anc_built.sub\n"
    )
    package = tmp_path / "isolation_anc_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import isolation_anc_maker\n")

    result = _run(tmp_path, "isolation_anc_pkg")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"checked": 1, "registering": 0, "failures": {}}


def test_a_module_a_finder_a_dependency_installs_at_import_serves_is_warmed_after_its_installer(tmp_path: Path) -> None:
    # The served module sorts before its installer, so only the order the installer's body ran in finds it.
    (tmp_path / "isolation_fin_installer.py").write_text(
        "import importlib.abc\nimport importlib.util\nimport sys\n\n\n"
        "class _Loader(importlib.abc.Loader):\n"
        "    def create_module(self, spec):\n        return None\n\n"
        "    def exec_module(self, module):\n        module.VALUE = 1\n\n\n"
        "class _Finder(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name == 'isolation_fin_found':\n"
        "            return importlib.util.spec_from_loader(name, _Loader())\n"
        "        return None\n\n\n"
        "sys.meta_path.append(_Finder())\n\n"
        "import isolation_fin_found\n"
    )
    package = tmp_path / "isolation_fin_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import isolation_fin_installer\n")

    result = _run(tmp_path, "isolation_fin_pkg")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"checked": 1, "registering": 0, "failures": {}}


def test_a_dependency_whose_module_class_refuses_attribute_writes_is_warmed(tmp_path: Path) -> None:
    (tmp_path / "isolation_guard_maker.py").write_text(
        "import sys\nimport types\n\n\nclass _Guarded(types.ModuleType):\n"
        "    def __setattr__(self, name, value):\n"
        "        raise AttributeError(f'{self.__name__}.{name} does not exist')\n\n\n"
        "sys.modules[__name__].__class__ = _Guarded\n"
    )
    package = tmp_path / "isolation_guard_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import isolation_guard_maker\n")

    result = _run(tmp_path, "isolation_guard_pkg")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"checked": 1, "registering": 0, "failures": {}}


def test_a_stand_in_binding_that_outlives_its_bound_fails_naming_the_binding(tmp_path: Path) -> None:
    package = tmp_path / "isolation_bind_bound_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")

    result = _run(tmp_path, "isolation_bind_bound_pkg", "--bind-timeout", "0.001")

    assert result.returncode != 0
    assert "the stand-in binding in the dependency probe did not finish within 0 s" in result.stderr


def test_a_warm_import_that_keeps_finishing_nested_modules_is_not_cut_off(tmp_path: Path) -> None:
    (tmp_path / "isolation_fk_b.py").write_text("import time\n\ntime.sleep(3.5)\n")
    (tmp_path / "isolation_fk_a.py").write_text("import time\n\nimport isolation_fk_b\n\ntime.sleep(3.5)\n")
    package = tmp_path / "isolation_fk_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import isolation_fk_a\n")

    result = _run(tmp_path, "isolation_fk_pkg", "--import-timeout", "5")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"checked": 1, "registering": 0, "failures": {}}


def test_a_warm_import_that_starts_and_finishes_no_module_for_the_bound_ends_the_run_naming_it(
    tmp_path: Path,
) -> None:
    # The module hangs only outside the dependency probe, whose import statements run through its
    # recording wrapper, so the probe warms it and the hang is met in the forking process.
    (tmp_path / "isolation_wd_hang.py").write_text(
        "import builtins\nimport time\n\nif builtins.__import__.__name__ != 'recording_import':\n"
        "    time.sleep(10**6)\n"
    )
    package = tmp_path / "isolation_wd_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("import isolation_wd_hang\n")

    result = _run(tmp_path, "isolation_wd_pkg", "--import-timeout", "5")

    assert result.returncode == 1
    assert (
        "the warm-up import of isolation_wd_hang started or finished no module for 5 s "
        "(innermost running: isolation_wd_hang)"
    ) in result.stderr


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


def test_a_submodule_of_a_dependency_whose_package_fails_partway_is_not_warmed(tmp_path: Path) -> None:
    (tmp_path / "isolation_partial_dep").mkdir()
    (tmp_path / "isolation_partial_dep" / "good.py").write_text("VALUE = 1\n")
    (tmp_path / "isolation_partial_dep" / "__init__.py").write_text(
        "from . import good\nimport isolation_partial_missing\n"
    )
    package = tmp_path / "isolation_partial_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("try:\n    import isolation_partial_dep\nexcept ImportError:\n    pass\n")

    assert _run_driver(tmp_path, "isolation_partial_pkg") == {"checked": 1, "registering": 0, "failures": {}}


def test_a_module_asked_for_before_a_finder_serving_its_import_exists_is_warmed_after_it(tmp_path: Path) -> None:
    (tmp_path / "isolation_early_check.py").write_text(
        "import importlib.util\n\nimportlib.util.find_spec('isolation_early_late')\n"
    )
    (tmp_path / "isolation_early_installer.py").write_text(
        "import importlib.abc\nimport importlib.util\nimport sys\n\n\n"
        "class _Loader(importlib.abc.Loader):\n"
        "    def create_module(self, spec):\n        return None\n\n"
        "    def exec_module(self, module):\n        module.VALUE = 1\n\n\n"
        "class _Finder(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name == 'isolation_early_served':\n"
        "            return importlib.util.spec_from_loader(name, _Loader())\n"
        "        return None\n\n\n"
        "sys.meta_path.append(_Finder())\n"
    )
    (tmp_path / "isolation_early_late.py").write_text("import isolation_early_served\n")
    package = tmp_path / "isolation_early_pkg"
    package.mkdir()
    (package / "__init__.py").write_text(
        "import isolation_early_check\nimport isolation_early_installer\nimport isolation_early_late\n"
    )

    assert _run_driver(tmp_path, "isolation_early_pkg") == {"checked": 1, "registering": 0, "failures": {}}
