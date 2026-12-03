"""Edge branches: defensive rejections, idempotent no-ops, and handle lifetime."""

from __future__ import annotations

import pytest
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import LABEL_DURABILITY, LABEL_SANDBOX, LABEL_WORKSPACE, ExecDeadline, permissive_policy

from tai42_sandbox_docker.exec_control import EXEC_WRAPPER
from tai42_sandbox_docker.provider import DockerSandbox, volume_name
from tai42_sandbox_docker.provider import _network_mode as network_mode
from tai42_sandbox_docker.readiness import ENGINE_UNREACHABLE_STATUS
from tai42_sandbox_docker.sessions import DockerSandboxExecHandle, DockerSandboxSession, engine_error
from tai42_sandbox_docker.settings import DockerSandboxSettings

from .conftest import FakeContainer, FakeDocker, FakeExec, attach_fake, bare_container


def _settings() -> DockerSandboxSettings:
    return DockerSandboxSettings(host="tcp://engine:2376")


def _sandbox(fake_docker: FakeDocker) -> DockerSandbox:
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=_settings())
    sandbox.bind_policy(permissive_policy())
    return sandbox


def _spec(**overrides) -> SandboxSessionSpec:
    base = {
        "image": "img:1",
        "workspace_key": "ws1",
        "durability": "ephemeral",
        "network": "egress",
        "ttl_seconds": 300,
    }
    base.update(overrides)
    return SandboxSessionSpec(**base)


def _session(container: FakeContainer) -> DockerSandboxSession:
    sandbox = DockerSandbox(docker=object(), attach=container.attach_exec, settings=_settings())
    return DockerSandboxSession(
        sandbox=sandbox,
        session_id=container.id,
        container=container,
        workspace_key="ws1",
        durability="ephemeral",
        base_env={},
    )


async def _wrapped_cat(container: FakeContainer) -> FakeExec:
    return await container.exec(cmd=["sh", "-c", EXEC_WRAPPER, "x1", "cat"])


def _handle(container: FakeContainer, exec_obj: FakeExec) -> DockerSandboxExecHandle:
    return DockerSandboxExecHandle(
        container=container,
        exec_obj=exec_obj,
        exec_id="x1",
        attachment=attach_fake(exec_obj),
        deadline=ExecDeadline.from_now(5),
        retype=engine_error,
        attach=container.attach_exec,
    )


# -- defensive provider branches -------------------------------------------------


def test_network_mode_rejects_unknown_tier() -> None:
    with pytest.raises(SandboxSpecRejectedError, match="network tier"):
        network_mode("wormhole")


async def test_settings_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("SANDBOX_DOCKER_HOST", "unix:///var/run/docker.sock")
    reset_all_settings()
    sandbox = DockerSandbox()  # no settings override -> the cached accessor
    assert sandbox._settings().host == "unix:///var/run/docker.sock"
    reset_all_settings()


async def test_internal_network_get_error_reraised(fake_docker: FakeDocker) -> None:
    async def _boom(name):
        raise DockerError(500, "network subsystem down")

    fake_docker.networks.get = _boom  # type: ignore[method-assign]
    sandbox = _sandbox(fake_docker)
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_internal_network(fake_docker)


async def test_destroy_when_volume_already_gone(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsGone", durability="persistent"))
    del fake_docker.store_volumes[volume_name("wsGone")]  # externally removed
    await sandbox.destroy_session(session.id)  # a 404 on the volume is a no-op


async def test_reconcile_swallows_missing_ephemeral_orphan(fake_docker: FakeDocker) -> None:
    orphan = FakeContainer(
        container_id="orphan-eph",
        name=None,  # no Names -> display name falls back to the id
        config={"Labels": {LABEL_SANDBOX: "1", LABEL_DURABILITY: "ephemeral", LABEL_WORKSPACE: "x"}},
    )
    orphan.delete_error = 404  # already gone when the sweep tries to remove it
    fake_docker.store_containers.append(orphan)
    sandbox = _sandbox(fake_docker)
    handled = await sandbox.recover_orphans()
    assert handled == ["destroyed the object orphan-eph with no row on workspace x, disks kept"]


# -- exec handle lifetime --------------------------------------------------------


async def test_write_stdin_on_a_closed_stream_raises() -> None:
    container = bare_container()
    exec_obj = await _wrapped_cat(container)
    handle = _handle(container, exec_obj)
    assert exec_obj.attachment is not None
    exec_obj.attachment.engine_ends()  # the connection is lost under the handle
    with pytest.raises(SandboxError, match="closed"):
        await handle.write_stdin(b"x")
    with pytest.raises(SandboxError, match="stream is closed"):
        await handle.write_stdin(b"y")
    assert exec_obj.attachment.written == []


async def test_a_kill_that_loses_the_engine_makes_the_next_create_re_prove_the_firewall() -> None:
    container = bare_container()
    session = _session(container)
    session._sandbox._engine_verified = True
    handle = await session.exec_start(["cat"], timeout_seconds=5)
    container.exec_error = ENGINE_UNREACHABLE_STATUS
    container.execs[0].inspect_raises = True
    with pytest.raises(SandboxError, match="docker engine error"):
        await handle.kill()
    assert session._sandbox._engine_verified is False


async def test_close_stdin_after_finished_is_noop() -> None:
    container = bare_container()
    exec_obj = await _wrapped_cat(container)
    handle = _handle(container, exec_obj)
    handle._finished = True
    await handle.close_stdin()  # returns without touching the stream


async def test_kill_when_already_exited() -> None:
    container = bare_container()
    exec_obj = await _wrapped_cat(container)
    exec_obj.running = False
    handle = _handle(container, exec_obj)
    await handle.kill()
    # Nothing was left to kill: the stream, stdin included, stays as it was until it ends.
    assert handle._finished is False
    assert handle._killed_status is None
    assert exec_obj.attachment is not None
    assert not exec_obj.attachment.closed.is_set()


async def test_kill_after_the_session_is_destroyed_is_a_no_op(fake_docker: FakeDocker) -> None:
    # The container is gone, and every process in it with it: the exec has certainly exited.
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec())
    handle = await session.exec_start(["sleep", "9"], timeout_seconds=30)
    await session.destroy()
    await handle.kill()
    await handle.kill()


async def test_kill_engine_error_is_typed() -> None:
    container = bare_container()
    exec_obj = await _wrapped_cat(container)
    exec_obj.started = True  # the engine runs it, as once its attach is made
    handle = _handle(container, exec_obj)
    container.exec_raises = True  # the sibling kill exec cannot be created
    with pytest.raises(SandboxError, match="docker engine error"):
        await handle.kill()
    assert handle._stopped is False


# -- file transfer misses --------------------------------------------------------


async def test_get_file_engine_error_is_typed() -> None:
    container = bare_container()
    container.get_archive_error = 500
    session = _session(container)
    with pytest.raises(SandboxError, match="docker engine error"):
        await session.get_file("note.txt")


async def test_get_file_on_directory_member_raises() -> None:
    container = bare_container()
    container.files["/workspace/adir"] = None  # a directory, not a readable file
    session = _session(container)
    with pytest.raises(SandboxIsADirectoryError, match=r"^path 'adir' is a directory$"):
        await session.get_file("adir")
    (response,) = container.docker.responses
    assert (response.body_read, response.closed) == (False, True)


async def test_get_file_reads_a_file_s_bytes_after_its_stat() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    session = _session(container)
    assert await session.get_file("note.txt") == b"bytes"
    stat, read = container.docker.responses
    assert (stat.body_read, stat.closed) == (False, True)
    assert (read.body_read, read.closed) == (True, True)


# -- symbolic links: read as what they resolve to ------------------------------------------


async def test_get_file_of_a_link_to_a_file_reads_the_target_in_three_archive_requests() -> None:
    container = bare_container()
    container.files["/workspace/real.txt"] = b"real bytes"
    container.links["/workspace/link.txt"] = "/workspace/real.txt"
    session = _session(container)
    assert await session.get_file("link.txt") == b"real bytes"
    link, target, read = container.docker.responses
    assert (link.body_read, link.closed) == (False, True)
    assert (target.body_read, target.closed) == (False, True)
    assert (read.body_read, read.closed) == (True, True)


async def test_get_file_of_a_link_to_a_directory_is_a_directory() -> None:
    container = bare_container()
    container.files["/workspace/dir"] = None
    container.links["/workspace/linkdir"] = "/workspace/dir"
    session = _session(container)
    with pytest.raises(SandboxIsADirectoryError, match=r"^path 'linkdir' is a directory$"):
        await session.get_file("linkdir")
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
    ]


async def test_get_file_of_a_dangling_link_is_a_miss_of_the_caller_s_path() -> None:
    container = bare_container()
    container.links["/workspace/dangling.txt"] = "/workspace/missing.txt"
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("dangling.txt")
    assert raised.value.path == "dangling.txt"


async def test_get_file_of_a_link_leaving_the_workspace_is_refused_after_one_request() -> None:
    container = bare_container()
    container.files["/etc/hostname"] = b"host"
    container.links["/workspace/outside.txt"] = "/etc/hostname"
    session = _session(container)
    with pytest.raises(SandboxPathOutsideWorkspaceError) as raised:
        await session.get_file("outside.txt")
    assert raised.value.path == "outside.txt"
    (response,) = container.docker.responses
    assert (response.body_read, response.closed) == (False, True)


async def test_get_file_of_a_link_to_the_marker_is_refused_with_nothing_read() -> None:
    container = bare_container()
    container.files["/workspace/.tai42-session"] = b"marker"
    container.links["/workspace/mark"] = "/workspace/.tai42-session"
    session = _session(container)
    with pytest.raises(SandboxPlatformPathError, match=r"^path mark is the platform's$"):
        await session.get_file("mark")
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
    ]


async def test_get_file_of_a_link_whose_target_is_again_a_link_raises() -> None:
    # The engine's stat names a link's ultimate target, so a target that is a link again is a workspace
    # changed between the two requests.
    container = bare_container()
    container.links["/workspace/link.txt"] = "/workspace/moved.txt"
    container.links["/workspace/moved.txt"] = "/workspace/real.txt"
    session = _session(container)
    with pytest.raises(SandboxError, match=r"link\.txt") as raised:
        await session.get_file("link.txt")
    assert type(raised.value) is SandboxError
    assert len(container.docker.responses) == 2


# -- symbolic links on an inner component: the path resolves component by component ------------------


async def test_get_file_through_an_inner_link_leaving_the_workspace_is_refused_after_one_request() -> None:
    container = bare_container()
    container.files["/etc/hostname"] = b"host"
    container.links["/workspace/outdir"] = "/etc"
    session = _session(container)
    with pytest.raises(SandboxPathOutsideWorkspaceError) as raised:
        await session.get_file("outdir/hostname")
    assert raised.value.path == "outdir/hostname"
    (response,) = container.docker.responses
    assert (response.body_read, response.closed) == (False, True)


async def test_get_file_of_the_marker_through_an_inner_link_is_refused_with_nothing_read() -> None:
    container = bare_container()
    container.files["/workspace/.tai42-session"] = b"marker"
    container.links["/workspace/rootlink"] = "/workspace"
    session = _session(container)
    with pytest.raises(SandboxPlatformPathError, match=r"^path rootlink/\.tai42-session is the platform's$"):
        await session.get_file("rootlink/.tai42-session")
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
        (False, True),
    ]


async def test_get_file_through_an_inner_link_into_the_workspace_reads_the_target_in_four_requests() -> None:
    # The link's stat, its target's, the file's, then the read.
    container = bare_container()
    container.files["/workspace/dir"] = None
    container.files["/workspace/dir/in.txt"] = b"in"
    container.links["/workspace/dirlink"] = "/workspace/dir"
    session = _session(container)
    assert await session.get_file("dirlink/in.txt") == b"in"
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
        (False, True),
        (True, True),
    ]


async def test_get_file_through_an_inner_link_whose_target_is_again_a_link_raises() -> None:
    container = bare_container()
    container.files["/workspace/dir"] = None
    container.files["/workspace/dir/in.txt"] = b"in"
    container.links["/workspace/dirlink"] = "/workspace/moved"
    container.links["/workspace/moved"] = "/workspace/dir"
    session = _session(container)
    with pytest.raises(SandboxError, match=r"symbolic link again") as raised:
        await session.get_file("dirlink/in.txt")
    assert type(raised.value) is SandboxError
    assert len(container.docker.responses) == 2


# -- a path under a regular file names nothing --------------------------------------------------


async def test_get_file_under_a_file_is_a_miss_of_the_caller_s_path_after_one_request() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("note.txt/x")
    assert raised.value.path == "note.txt/x"
    (response,) = container.docker.responses
    assert (response.body_read, response.closed) == (False, True)


async def test_get_file_under_a_link_to_a_file_is_a_miss_of_the_caller_s_path_after_two_requests() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    container.links["/workspace/filelink"] = "/workspace/note.txt"
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("filelink/x")
    assert raised.value.path == "filelink/x"
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
    ]


async def test_get_file_through_a_dangling_inner_link_is_a_miss_of_the_caller_s_path() -> None:
    container = bare_container()
    container.links["/workspace/dang"] = "/workspace/missing"
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("dang/x")
    assert raised.value.path == "dang/x"


# -- a link whose target lies under a regular file names nothing -----------------------------------


@pytest.mark.parametrize("path", ["dlink", "dlink/z"])
async def test_get_file_of_a_link_whose_target_lies_under_a_file_is_a_miss_after_one_request(path: str) -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    container.links["/workspace/dlink"] = "/workspace/note.txt/y"
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file(path)
    assert raised.value.path == path
    assert container.docker.requested == ["/workspace/dlink"]


async def test_a_component_s_stat_failing_with_another_engine_error_raises_the_engine_error() -> None:
    container = bare_container()
    container.get_archive_error = 500
    session = _session(container)
    with pytest.raises(SandboxError, match=r"docker engine error \[500\]") as raised:
        await session.get_file("dir/in.txt")
    assert not isinstance(raised.value, SandboxFileNotFoundError)
    assert container.docker.requested == ["/workspace/dir"]


def _changed_after_the_stat(container: FakeContainer, change) -> None:
    """Apply ``change`` to the container's workspace once the provider's first archive request is answered."""
    answer = container.archive_response

    def changing(path: str):
        response = answer(path)
        change()
        container.archive_response = answer  # type: ignore[method-assign]
        return response

    container.archive_response = changing  # type: ignore[method-assign]


async def test_get_file_of_a_file_turned_into_a_directory_after_its_resolution_is_a_directory_unread() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    _changed_after_the_stat(container, lambda: container.files.update({"/workspace/note.txt": None}))
    session = _session(container)
    with pytest.raises(SandboxIsADirectoryError, match=r"^path 'note.txt' is a directory$"):
        await session.get_file("note.txt")
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
    ]


async def test_get_file_of_a_file_turned_into_a_link_after_its_resolution_raises_unread() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    _changed_after_the_stat(container, lambda: container.links.update({"/workspace/note.txt": "/workspace/x"}))
    session = _session(container)
    with pytest.raises(SandboxError, match=r"symbolic link again") as raised:
        await session.get_file("note.txt")
    assert type(raised.value) is SandboxError
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
    ]


async def test_get_file_of_a_file_whose_directory_became_a_file_after_its_resolution_is_a_miss() -> None:
    container = bare_container()
    container.files["/workspace/dir"] = None
    container.files["/workspace/dir/in.txt"] = b"in"
    answer = container.archive_response
    answered: list[str] = []

    def changing(path: str):
        response = answer(path)
        answered.append(path)
        if len(answered) == 2:
            del container.files["/workspace/dir/in.txt"]
            container.files["/workspace/dir"] = b"now a file"
        return response

    container.archive_response = changing  # type: ignore[method-assign]
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("dir/in.txt")
    assert raised.value.path == "dir/in.txt"
    assert container.docker.requested == ["/workspace/dir", "/workspace/dir/in.txt", "/workspace/dir/in.txt"]


async def test_get_file_of_a_file_removed_after_its_resolution_is_a_miss() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    _changed_after_the_stat(container, lambda: container.files.pop("/workspace/note.txt"))
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("note.txt")
    assert raised.value.path == "note.txt"
