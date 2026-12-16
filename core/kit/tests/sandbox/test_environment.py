"""The layout of a prepared environment under its mount: the commands that build it and its ``PATH`` entries."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages, SandboxError

from tai42_kit.sandbox.environment import materialisation_commands, path_entries

_MOUNT = "/opt/env"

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
    assert install == ["/opt/env/venv/bin/pip", "install", "alpha==1.0", "beta[extra]>=2"]


def _run(argv: list[str], *path: Path) -> str:
    """``argv``'s output, run with ``path`` alone on ``PATH``."""
    env = {"PATH": os.pathsep.join(map(str, path))}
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
    system = f"{sys.base_prefix}/bin/python{sys.version_info.major}.{sys.version_info.minor}"
    for _, *arguments in materialisation_commands(_definition(pip=["alpha"]), str(tmp_path))[:-1]:
        _run([system, *arguments])

    assert (_site_packages(tmp_path / "venv") / "base.pth").read_bytes() == b""
    assert "include-system-site-packages = true" in (tmp_path / "venv" / "pyvenv.cfg").read_text().splitlines()


def test_npm_packages_are_installed_globally_under_their_prefix() -> None:
    assert materialisation_commands(_definition(npm=["gamma@1.0.0", "@scope/delta"]), _MOUNT) == [
        ["npm", "install", "-g", "--prefix", "/opt/env/node", "gamma@1.0.0", "@scope/delta"],
    ]


def test_both_package_lists_are_built_side_by_side() -> None:
    pip = materialisation_commands(_definition(pip=["alpha"]), _MOUNT)
    assert materialisation_commands(_definition(pip=["alpha"], npm=["gamma"]), _MOUNT) == [
        *pip[:-1],
        ["/opt/env/venv/bin/pip", "install", "alpha"],
        ["npm", "install", "-g", "--prefix", "/opt/env/node", "gamma"],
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
