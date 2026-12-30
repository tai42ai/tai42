"""What a local session sees of the host, and what it cannot change, on this host.

A session's command runs in the session's own namespaces with no capability: it lists the session's own
processes, sees nothing of the provider's root but a prepared directory it runs on, cannot rewrite the
namespace's rules or mount, and reads its environment from a file of the namespace's own private directory that the
host's disk never holds. A host lacking a tool the provider runs is refused with its name, at the head of a
create and of a prepare.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages, SandboxRefusedError
from tai42_sandbox_local import host_tools
from tai42_sandbox_local.environments import HostEnvironments
from tai42_sandbox_local.host_tools import find_host_tools

from ._support import SESSION_HOME, LocalSandbox, compute_directory, run, session_spec, shell

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

# The words a refused call of an unprivileged process prints.
_REFUSALS = ("Permission denied", "not permitted", "must be superuser")


async def test_a_session_lists_its_own_processes_and_nothing_of_the_root_but_its_environment(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    other = await sandbox.create_session(session_spec("other", durability="persistent"))
    prepared = await sandbox.prepare_environment(
        PreparedEnvironment(base_image="host", packages=PreparedEnvironmentPackages(), home_path=SESSION_HOME)
    )
    session = await sandbox.create_session(session_spec("seeing", image=None, prepared_environment=prepared))
    listed = await shell(session, "cd /proc && echo [0-9]*; tr '\\0' ' ' < /proc/1/cmdline")
    pids, holder = listed.stdout.splitlines()
    assert sorted(int(pid) for pid in pids.split())[0] == 1, pids
    assert len(pids.split()) < 5, pids
    assert "tai42_sandbox_local.holder" in holder, holder
    environment = HostEnvironments(local_root).directory(prepared.cache_key)
    seen = await shell(session, f"find {local_root} -mindepth 1")
    assert seen.stdout.split() == [str(environment.parent), str(environment)], seen.stdout
    assert str(compute_directory(await sandbox.read_session(other.id))) not in seen.stdout


async def test_a_session_cannot_lift_its_rules_or_mount(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec("lift"))
    iptables = find_host_tools("none").iptables_restore.removesuffix("-restore")
    for argv in ((iptables, "-F"), ("mount", "-t", "tmpfs", "tmpfs", "/mnt")):
        refused = await run(session, *argv)
        assert refused.exit_code != 0, argv
        assert any(word in refused.stderr for word in _REFUSALS), (argv, refused.stderr)


async def test_the_environment_file_is_the_namespace_s_own(sandbox: LocalSandbox, local_root: Path) -> None:
    secret = "a-value-the-host-disk-never-holds"
    session = await sandbox.create_session(session_spec("env-file", env={"SESSION_VALUE": SecretStr(secret)}))
    read = await shell(session, 'echo "$SESSION_VALUE"; grep -c SESSION_VALUE /.tai42/tai-env')
    assert read.stdout.split() == [secret, "1"], read.stderr
    compute = compute_directory(await sandbox.read_session(session.id))
    assert not any(secret.encode() in path.read_bytes() for path in local_root.rglob("*") if path.is_file())
    await session.destroy()
    assert not compute.exists()


async def test_a_session_whose_temp_folder_was_emptied_goes_on(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec("emptied", env={"SESSION_VALUE": SecretStr("kept")}))
    # Emptied only where it is the session's own, never the host's.
    emptied = await shell(session, 'touch /tmp/a && [ "$(ls -A /tmp)" = a ] && rm -rf /tmp/*')
    assert emptied.exit_code == 0, emptied.stderr
    read = await shell(session, 'echo "$SESSION_VALUE"; ls -A /tmp')
    assert (read.exit_code, read.stdout) == (0, "kept\n"), read.stderr


@pytest.fixture
def path_without_pasta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``PATH`` a directory linking every tool the provider finds but ``pasta``, the system directories left out."""
    tools = find_host_tools("none")
    directory = tmp_path / "bin-without-pasta"
    directory.mkdir()
    for name, path in dataclasses.asdict(tools).items():
        if name != "pasta":
            (directory / Path(path).name).symlink_to(path)
    monkeypatch.setenv("PATH", str(directory))
    monkeypatch.setattr(host_tools, "_SYSTEM_DIRECTORIES", ())


@pytest.mark.usefixtures("path_without_pasta")
async def test_a_host_without_pasta_is_refused_at_the_create_and_the_prepare(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    with pytest.raises(SandboxRefusedError, match="the local provider needs pasta on the host for the internal tier"):
        await sandbox.create_session(session_spec("no-pasta", network="internal"))
    with pytest.raises(SandboxRefusedError, match="the local provider needs pasta on the host for the egress tier"):
        await sandbox.prepare_environment(
            PreparedEnvironment(
                base_image="host", packages=PreparedEnvironmentPackages(pip=["wheel"]), home_path=SESSION_HOME
            )
        )
    # Nothing of a session or an environment was made: the host's lock at most.
    made = {path.relative_to(local_root).as_posix() for path in local_root.rglob("*")}
    assert made <= {".tai-sandbox", ".tai-sandbox/lock"}, made
