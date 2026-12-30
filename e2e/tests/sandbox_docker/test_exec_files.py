"""The files the platform keeps in a session's container and those a put lays there, on the REAL Docker provider.

An exec whose command leaves a process holding its output ends once that process has ended,
and leaves no output identity of its own behind there: the next exec in the session lists
only its own. A session whose command empties ``/tmp`` runs the next ones with its environment, and stops one that runs.
What a put lays belongs to the user the image runs as, root where it names none, whose commands change it.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import io
import tarfile
import time
import uuid

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import SandboxSessionSpec, SandboxStreamExit
from tai42_kit.sandbox.conformance_harness import tar_of

from ._support import TEST_HOME, TEST_IMAGE, open_sandbox

# The test image run as a user of its own, who owns the workspace's directory.
_OWN_USER_DOCKERFILE = f"""\
FROM {TEST_IMAGE}
RUN mkdir /workspace && chown 1000:1000 /workspace
USER 1000:1000
"""


def _folder_of_another_user() -> bytes:
    """A tar of the directory ``sub`` holding ``b.txt``, both owned by a user the image does not run as."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, kind, mode in (("sub", tarfile.DIRTYPE, 0o755), ("sub/b.txt", tarfile.REGTYPE, 0o644)):
            member = tarfile.TarInfo(name)
            member.type, member.mode = kind, mode
            member.uid = member.gid = 501
            tar.addfile(member)
    return stream.getvalue()


@pytest.mark.needs("no-stack", "helper:docker-engine")
async def test_an_exec_whose_output_a_process_it_started_held_leaves_no_identity_behind() -> None:
    spec = SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key="exec-files-identity",
        durability="ephemeral",
        network="egress",
        home_path=TEST_HOME,
        ttl_seconds=300,
    )
    async with open_sandbox() as sandbox:
        session = await sandbox.create_session(spec)
        try:
            # The holder inherits the exec's stdout and outlives the command; the exec ends once
            # it has ended by itself.
            started = time.monotonic()
            held = await session.exec(["sh", "-c", "setsid sh -c 'sleep 1' &"], timeout_seconds=30)
            took = time.monotonic() - started
            assert held.exit_code == 0
            assert took >= 1
            listing = await session.exec(
                ["sh", "-c", "ls /run/tai42 | grep '^tai-exec\\..*\\.out$'"], timeout_seconds=30
            )
            assert listing.exit_code == 0
            assert len(listing.stdout.splitlines()) == 1, listing.stdout
        finally:
            await session.destroy()


@pytest.mark.needs("no-stack", "helper:docker-engine")
async def test_a_session_whose_temp_folder_was_emptied_goes_on() -> None:
    spec = SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key="exec-files-emptied",
        durability="ephemeral",
        network="egress",
        home_path=TEST_HOME,
        ttl_seconds=300,
        env={"SESSION_VALUE": SecretStr("kept")},
    )
    async with open_sandbox() as sandbox:
        session = await sandbox.create_session(spec)
        try:
            running = await session.exec_start(["sleep", "300"], timeout_seconds=300)
            emptied = await session.exec(["sh", "-c", "touch /tmp/a && rm -rf /tmp/* /tmp/.[!.]*"], timeout_seconds=30)
            assert emptied.exit_code == 0, emptied.stderr
            read = await session.exec(["sh", "-c", 'echo "$SESSION_VALUE"; ls -A /tmp'], timeout_seconds=30)
            assert (read.exit_code, read.stdout) == (0, "kept\n"), read.stderr
            await running.kill()
            assert [item async for item in running.output] == [SandboxStreamExit(exit_code=137)]
        finally:
            await session.destroy()


@pytest.mark.needs("no-stack", "helper:docker-engine")
async def test_a_command_changes_the_files_put_into_the_session_of_an_image_with_a_user_of_its_own() -> None:
    image = f"put-owner:{uuid.uuid4().hex}"
    spec = SandboxSessionSpec(
        image=image,
        workspace_key="exec-files-owner",
        durability="ephemeral",
        network="egress",
        home_path="/tmp",
        ttl_seconds=300,
    )
    async with open_sandbox() as sandbox:
        docker = await sandbox._engine.client()
        await docker.images.build(
            fileobj=io.BytesIO(tar_of(("file", "Dockerfile", _OWN_USER_DOCKERFILE.encode()))),
            encoding="identity",
            tag=image,
        )
        try:
            session = await sandbox.create_session(spec)
            try:
                await session.put_file("notes/a.txt", b"put\n")
                await session.put_file("tree", _folder_of_another_user(), directory=True)
                changed = await session.exec(
                    [
                        "sh",
                        "-ec",
                        "echo more >> notes/a.txt; touch notes/new; echo more >> tree/sub/b.txt; touch tree/sub/new;"
                        " cat notes/a.txt tree/sub/b.txt",
                    ],
                    timeout_seconds=30,
                )
                assert (changed.exit_code, changed.stdout) == (0, "put\nmore\nmore\n"), changed.stderr
            finally:
                await session.destroy()
        finally:
            await docker.images.delete(image, force=True)


@pytest.mark.needs("no-stack", "helper:docker-engine")
async def test_a_command_changes_a_folder_put_into_the_session_of_an_image_that_names_no_user() -> None:
    spec = SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key="exec-files-root-owner",
        durability="ephemeral",
        network="egress",
        home_path=TEST_HOME,
        ttl_seconds=300,
    )
    async with open_sandbox() as sandbox:
        session = await sandbox.create_session(spec)
        try:
            await session.put_file("tree", _folder_of_another_user(), directory=True)
            changed = await session.exec(
                ["sh", "-ec", "echo more >> tree/sub/b.txt; touch tree/sub/new; cat tree/sub/b.txt"],
                timeout_seconds=30,
            )
            assert (changed.exit_code, changed.stdout) == (0, "more\n"), changed.stderr
        finally:
            await session.destroy()
