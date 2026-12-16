"""The layout of a prepared environment under its mount: the commands that build it and its ``PATH`` entries."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages, SandboxError

from tai42_kit.sandbox.environment import materialisation_commands, path_entries

_MOUNT = "/opt/env"

_INSTALL = [
    "env",
    "PYTHONNOUSERSITE=1",
    "/opt/env/venv/bin/python3",
    "-m",
    "pip",
    "install",
    "--no-user",
    "--prefix",
    "/opt/env/venv",
    "--target",
    "",
]

_VENV = ["python3", "-m", "venv", "--system-site-packages", "/opt/env/venv"]


def _definition(
    *, apt: list[str] | None = None, pip: list[str] | None = None, npm: list[str] | None = None
) -> PreparedEnvironment:
    packages = PreparedEnvironmentPackages(apt=apt or [], pip=pip or [], npm=npm or [])
    return PreparedEnvironment(base_image="base:1", packages=packages, home_path="/home/u")


def test_pip_packages_are_installed_in_a_virtual_environment_made_first() -> None:
    made, layered, install = materialisation_commands(_definition(pip=["alpha==1.0", "beta[extra]>=2"]), _MOUNT)
    assert made == _VENV
    assert layered == ["python3", "-c", layered[2], "/opt/env/venv"]
    assert install == [*_INSTALL, "alpha==1.0", "beta[extra]>=2"]


_SYSTEM_PYTHON = f"{sys.base_prefix}/bin/python{sys.version_info.major}.{sys.version_info.minor}"


def _run(argv: list[str], *path: Path, **env: str) -> str:
    """``argv``'s output, run in ``env`` alone with ``path`` as its ``PATH``."""
    env["PATH"] = os.pathsep.join(map(str, path))
    ran = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
    assert ran.returncode == 0, ran.stderr
    return ran.stdout.strip()


def _site_packages(venv: Path) -> Path:
    [directory] = venv.glob("lib/python*/site-packages")
    return directory


def test_a_virtual_environment_s_own_packages_stay_importable_under_the_installed_ones(tmp_path: Path) -> None:
    outer, mount, linked = tmp_path / "outer", tmp_path / "mount", tmp_path / "linked"
    _run([sys.executable, "-m", "venv", "--without-pip", str(outer)])
    linked.mkdir()
    for directory, module in ((_site_packages(outer), "marker"), (linked, "linked_marker")):
        (directory / f"{module}.py").write_text("ORIGIN = 'outer'\n")
    (_site_packages(outer) / "linked.pth").write_text(f"{linked}\n")

    for argv in materialisation_commands(_definition(pip=["alpha"]), str(mount))[:-1]:
        _run(argv, outer / "bin")

    session_path = (*map(Path, path_entries(str(mount))), outer / "bin")
    origins = ["python3", "-c", "import linked_marker, marker; print(linked_marker.ORIGIN, marker.ORIGIN)"]
    assert _run(origins, *session_path) == "outer outer"
    (_site_packages(mount / "venv") / "marker.py").write_text("ORIGIN = 'installed'\n")
    assert _run(origins, *session_path) == "outer installed"


def test_a_system_interpreter_adds_no_directory_of_its_own(tmp_path: Path) -> None:
    for _, *arguments in materialisation_commands(_definition(pip=["alpha"]), str(tmp_path))[:-1]:
        _run([_SYSTEM_PYTHON, *arguments])

    assert (_site_packages(tmp_path / "venv") / "base.pth").read_bytes() == b""
    assert "include-system-site-packages = true" in (tmp_path / "venv" / "pyvenv.cfg").read_text().splitlines()


def _wheel(directory: Path, name: str, *requires: str) -> Path:
    """A wheel of ``name``, one empty module, that requires ``requires``."""
    wheel, record = directory / f"{name}-1.0-py3-none-any.whl", f"{name}-1.0.dist-info"
    needed = "".join(f"Requires-Dist: {required}\n" for required in requires)
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{name}.py", "")
        archive.writestr(f"{record}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n{needed}")
        archive.writestr(f"{record}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{record}/RECORD", "")
    return wheel


@pytest.mark.parametrize("held", [("alpha", "beta"), ("beta",)], ids=["the-listed-package", "its-dependency"])
def test_what_the_preparing_user_s_own_site_holds_is_installed_all_the_same(
    tmp_path: Path, held: tuple[str, ...]
) -> None:
    wheels, mount = tmp_path / "wheels", tmp_path / "mount"
    wheels.mkdir()
    made = {"alpha": _wheel(wheels, "alpha", "beta"), "beta": _wheel(wheels, "beta")}
    preparer, session = str(tmp_path / "preparer"), str(tmp_path / "session")
    user_site = _run([_SYSTEM_PYTHON, "-c", "import site; print(site.getusersitepackages())"], HOME=preparer)
    for name in held:
        zipfile.ZipFile(made[name]).extractall(user_site)

    offline = {"PIP_CONFIG_FILE": os.devnull, "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(wheels)}
    _prepare(mount, HOME=preparer, **offline)

    _run(["python3", "-c", "import alpha, beta"], *map(Path, path_entries(str(mount))), HOME=session)


@pytest.mark.parametrize("destination", ["user = true", "target = {elsewhere}", "prefix = {elsewhere}"])
def test_the_preparing_user_s_pip_configuration_fetches_the_packages_and_moves_them_nowhere(
    tmp_path: Path, destination: str
) -> None:
    wheels, mount, elsewhere = tmp_path / "wheels", tmp_path / "mount", tmp_path / "elsewhere"
    wheels.mkdir()
    _wheel(wheels, "alpha", "beta")
    _wheel(wheels, "beta")
    preparer, session = tmp_path / "preparer", str(tmp_path / "session")
    configuration = preparer / ".config" / "pip" / "pip.conf"
    configuration.parent.mkdir(parents=True)
    configuration.write_text(
        f"[global]\nno-index = true\nfind-links = {wheels}\n[install]\n{destination.format(elsewhere=elsewhere)}\n"
    )

    _prepare(mount, HOME=str(preparer))

    _run(["python3", "-c", "import alpha, beta"], *map(Path, path_entries(str(mount))), HOME=session)
    assert not elsewhere.exists()
    assert not (preparer / ".local").exists()


def _prepare(mount: Path, **env: str) -> None:
    """Run the commands that install ``alpha`` under ``mount`` in ``env`` alone, ``python3`` the system's."""
    for program, *arguments in materialisation_commands(_definition(pip=["alpha"]), str(mount)):
        _run([_SYSTEM_PYTHON if program == "python3" else shutil.which(program) or program, *arguments], **env)


def test_npm_packages_are_installed_globally_under_their_prefix() -> None:
    assert materialisation_commands(_definition(npm=["gamma@1.0.0", "@scope/delta"]), _MOUNT) == [
        ["npm", "install", "-g", "--prefix", "/opt/env/node", "--bin-links", "gamma@1.0.0", "@scope/delta"],
    ]


def test_both_package_lists_are_built_side_by_side() -> None:
    pip = materialisation_commands(_definition(pip=["alpha"]), _MOUNT)
    assert materialisation_commands(_definition(pip=["alpha"], npm=["gamma"]), _MOUNT) == [
        *pip[:-1],
        [*_INSTALL, "alpha"],
        ["npm", "install", "-g", "--prefix", "/opt/env/node", "--bin-links", "gamma"],
    ]


@pytest.mark.parametrize("mount", [_MOUNT, "/cache/sha256:ab"])
@pytest.mark.parametrize(
    "definition",
    [_definition(), _definition(apt=["epsilon"]), PreparedEnvironment(image="custom:1", home_path="/home/u")],
    ids=["no-packages", "apt-alone", "image"],
)
def test_a_definition_with_no_pip_and_no_npm_packages_runs_nothing(definition: PreparedEnvironment, mount: str) -> None:
    assert materialisation_commands(definition, mount) == []


@pytest.mark.parametrize("definition", [_definition(pip=["alpha"]), _definition(npm=["gamma"])], ids=["pip", "npm"])
def test_a_mount_path_cannot_carry_is_refused_by_name(definition: PreparedEnvironment) -> None:
    with pytest.raises(SandboxError, match=r"/cache/sha256:ab.*PATH"):
        materialisation_commands(definition, "/cache/sha256:ab")


def test_the_path_entries_are_the_command_directories_of_both_layouts() -> None:
    assert path_entries(_MOUNT) == ("/opt/env/venv/bin", "/opt/env/node/bin")


def test_path_entries_refuse_a_mount_path_cannot_carry() -> None:
    with pytest.raises(SandboxError, match=r"/cache/sha256:ab.*PATH"):
        path_entries("/cache/sha256:ab")
