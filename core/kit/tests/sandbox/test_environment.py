"""The layout of a prepared environment under its mount: the commands that build it and its ``PATH`` entries."""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages, SandboxError

from tai42_kit.sandbox.environment import materialisation_commands, path_entries

_MOUNT = "/opt/env"

_VENV = ["python", "-m", "venv", "/opt/env/venv"]


def _definition(
    *, apt: list[str] | None = None, pip: list[str] | None = None, npm: list[str] | None = None
) -> PreparedEnvironment:
    packages = PreparedEnvironmentPackages(apt=apt or [], pip=pip or [], npm=npm or [])
    return PreparedEnvironment(base_image="base:1", packages=packages, home_path="/home/u")


def test_pip_packages_are_installed_in_a_virtual_environment_made_first() -> None:
    assert materialisation_commands(_definition(pip=["alpha==1.0", "beta[extra]>=2"]), _MOUNT) == [
        _VENV,
        ["/opt/env/venv/bin/pip", "install", "alpha==1.0", "beta[extra]>=2"],
    ]


def test_npm_packages_are_installed_globally_under_their_prefix() -> None:
    assert materialisation_commands(_definition(npm=["gamma@1.0.0", "@scope/delta"]), _MOUNT) == [
        ["npm", "install", "-g", "--prefix", "/opt/env/node", "gamma@1.0.0", "@scope/delta"],
    ]


def test_both_package_lists_are_built_side_by_side() -> None:
    assert materialisation_commands(_definition(pip=["alpha"], npm=["gamma"]), _MOUNT) == [
        _VENV,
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
