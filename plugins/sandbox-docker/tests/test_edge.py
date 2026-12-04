"""Edge branches: defensive rejections, idempotent no-ops, and handle lifetime."""

from __future__ import annotations

import pytest
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxPathOutsideWorkspaceError,
    SandboxRefusedError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import LABEL_DURABILITY, LABEL_SANDBOX, LABEL_WORKSPACE, ExecDeadline, permissive_policy
from tai42_kit.sandbox.path_walk import walk_workspace_path
from tai42_kit.sandbox.session import PathEntry

from tai42_sandbox_docker.exec_control import EXEC_WRAPPER
from tai42_sandbox_docker.provider import DockerSandbox, volume_name
from tai42_sandbox_docker.provider import _network_mode as network_mode
from tai42_sandbox_docker.readiness import ENGINE_UNREACHABLE_STATUS
from tai42_sandbox_docker.sessions import WORKSPACE_PATH, DockerSandboxExecHandle, DockerSandboxSession, engine_error
from tai42_sandbox_docker.settings import DockerSandboxSettings

from .conftest import FakeArchiveResponse, FakeContainer, FakeDocker, FakeExec, attach_fake, bare_container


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


async def test_a_walk_over_an_object_already_gone_when_its_destroy_runs_reports_no_act(fake_docker: FakeDocker) -> None:
    orphan = FakeContainer(
        container_id="orphan-eph",
        name=None,  # no Names -> display name falls back to the id
        config={"Labels": {LABEL_SANDBOX: "1", LABEL_DURABILITY: "ephemeral", LABEL_WORKSPACE: "x"}},
    )
    orphan.delete_error = 404  # already gone when the sweep tries to remove it
    fake_docker.store_containers.append(orphan)
    sandbox = _sandbox(fake_docker)
    assert await sandbox.recover_orphans() == []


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
    handle = await session.exec_start(["cat"], cwd=WORKSPACE_PATH, timeout_seconds=5)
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
    handle = await session.exec_start(["sleep", "9"], cwd=WORKSPACE_PATH, timeout_seconds=30)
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


# -- what is at a path: the engine's stat of its archive ---------------------------------------


async def test_stat_path_answers_a_file_and_a_directory_closing_each_archive_unread() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    container.files["/workspace/dir"] = None
    session = _session(container)
    assert await session.stat_path("/workspace/note.txt") == PathEntry("file", None)
    assert await session.stat_path("/workspace/dir") == PathEntry("directory", None)
    assert [(response.body_read, response.closed) for response in container.docker.responses] == [
        (False, True),
        (False, True),
    ]


async def test_stat_path_answers_nothing_where_the_engine_finds_nothing() -> None:
    session = _session(bare_container())
    assert await session.stat_path("/workspace/absent") is None


async def test_stat_path_answers_a_link_with_its_own_target_read_from_the_archive() -> None:
    container = bare_container()
    container.files["/workspace/real.txt"] = b"bytes"
    container.links["/workspace/link.txt"] = "real.txt"
    session = _session(container)
    assert await session.stat_path("/workspace/link.txt") == PathEntry("symlink", "real.txt")
    assert [response.closed for response in container.docker.responses] == [True]


async def test_stat_path_answers_a_link_to_a_link_with_the_first_hop_alone() -> None:
    container = bare_container()
    container.files["/workspace/real.txt"] = b"bytes"
    container.links["/workspace/one"] = "two"
    container.links["/workspace/two"] = "real.txt"
    session = _session(container)
    assert await session.stat_path("/workspace/one") == PathEntry("symlink", "two")
    assert container.docker.requested == ["/workspace/one"]


async def test_a_route_back_into_the_workspace_through_a_link_outside_it_is_refused() -> None:
    container = bare_container()
    container.files["/workspace/y"] = b"inside"
    container.files["/tmp"] = None
    container.links["/tmp/x"] = "/workspace/y"
    container.links["/workspace/l"] = "../tmp/x"
    session = _session(container)
    with pytest.raises(SandboxPathOutsideWorkspaceError) as refused:
        await walk_workspace_path("l", root=WORKSPACE_PATH, stat=session.stat_path)
    assert refused.value.path == "l"
    assert container.docker.requested == ["/workspace/l"]


def _readlinks(container: FakeContainer) -> list[list[str]]:
    return [exec_obj.cmd[4:] for exec_obj in container.execs if exec_obj.cmd[4:5] == ["readlink"]]


async def test_stat_path_answers_a_link_whose_target_lies_under_a_file_with_its_own_target_read_in_the_container() -> (
    None
):
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    container.links["/workspace/dlink"] = "note.txt/y"
    session = _session(container)
    assert await session.stat_path("/workspace/dlink") == PathEntry("symlink", "note.txt/y")
    assert container.docker.requested == ["/workspace/dlink"]
    assert _readlinks(container) == [["readlink", "/workspace/dlink"]]


async def test_stat_path_answers_a_link_whose_target_lies_under_a_file_outside_with_its_own_target() -> None:
    container = bare_container()
    container.files["/etc/passwd"] = b"root"
    container.links["/workspace/elink"] = "/etc/passwd/x"
    session = _session(container)
    assert await session.stat_path("/workspace/elink") == PathEntry("symlink", "/etc/passwd/x")
    assert container.docker.requested == ["/workspace/elink"]


async def test_stat_path_where_the_path_is_no_link_once_the_engine_failed_on_it_raises() -> None:
    container = bare_container()
    container.files["/workspace/file"] = b"bytes"
    session = _session(container)
    with pytest.raises(SandboxError, match=r"^readlink of '/workspace/file/x' failed \(exit 1\)"):
        await session.stat_path("/workspace/file/x")


# A link target of one byte that is no UTF-8, as the host's filesystem encoding carries it.
_NOT_UTF8 = b"\xff".decode("utf-8", "surrogateescape")


@pytest.mark.parametrize(
    "links",
    [
        {"/workspace/l": _NOT_UTF8},
        {"/workspace/l": _NOT_UTF8, f"/workspace/{_NOT_UTF8}": "l"},
    ],
    ids=["read-from-the-archive", "read-in-the-container"],
)
async def test_stat_path_refuses_a_link_whose_target_is_no_utf8(links: dict[str, str]) -> None:
    container = bare_container()
    container.links.update(links)
    session = _session(container)
    with pytest.raises(
        SandboxRefusedError,
        match=r"^the symbolic link '/workspace/l' names a target that is no UTF-8, which this runtime cannot follow$",
    ):
        await session.stat_path("/workspace/l")


async def test_a_loop_inside_the_workspace_is_refused_after_three_engine_reads_and_three_readlinks() -> None:
    container = bare_container()
    container.links["/workspace/loop-a"] = "loop-b"
    container.links["/workspace/loop-b"] = "loop-a"
    session = _session(container)
    with pytest.raises(SandboxRefusedError, match=r"^path 'loop-a' follows too many symbolic links$"):
        await walk_workspace_path("loop-a", root=WORKSPACE_PATH, stat=session.stat_path)
    assert container.docker.requested == ["/workspace/loop-a", "/workspace/loop-b", "/workspace/loop-a"]
    assert len(_readlinks(container)) == 3


@pytest.mark.parametrize(
    "outside",
    [
        {"/tmp/x": "/workspace/file/y"},
        {"/tmp/x": "/tmp/a", "/tmp/a": "/tmp/x"},
    ],
    ids=["through-a-file", "a-loop"],
)
async def test_a_route_back_through_a_link_outside_whose_evaluation_fails_is_refused(outside: dict[str, str]) -> None:
    container = bare_container()
    container.files["/workspace/file"] = b"bytes"
    container.files["/tmp"] = None
    container.links.update(outside)
    container.links["/workspace/l"] = "../tmp/x"
    session = _session(container)
    with pytest.raises(SandboxPathOutsideWorkspaceError) as refused:
        await walk_workspace_path("l", root=WORKSPACE_PATH, stat=session.stat_path)
    assert refused.value.path == "l"
    assert container.docker.requested == ["/workspace/l"]


async def test_stat_path_failing_not_a_directory_by_no_lstat_raises_the_engine_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = bare_container()

    def a_failure(path: str) -> FakeArchiveResponse:
        raise DockerError(500, f"open {path}: not a directory")

    monkeypatch.setattr(container, "archive_response", a_failure)
    session = _session(container)
    with pytest.raises(SandboxError, match=r"^docker engine error \[500\]: open /workspace/x: not a directory$"):
        await session.stat_path("/workspace/x")


async def test_stat_path_answers_a_looping_link_with_its_own_target_read_in_the_container() -> None:
    container = bare_container()
    container.links["/workspace/loop-a"] = "loop-b"
    container.links["/workspace/loop-b"] = "loop-a"
    session = _session(container)
    assert await session.stat_path("/workspace/loop-a") == PathEntry("symlink", "loop-b")
    assert container.docker.requested == ["/workspace/loop-a"]
    assert _readlinks(container) == [["readlink", "/workspace/loop-a"]]


async def test_stat_path_on_a_removed_container_raises_the_engine_error() -> None:
    container = bare_container()
    container.deleted = True
    session = _session(container)
    with pytest.raises(SandboxError, match=r"^docker engine error \[404\]: No such container: "):
        await session.stat_path("/workspace/note.txt")


async def test_stat_path_failing_with_another_engine_error_raises_the_engine_error() -> None:
    container = bare_container()
    container.get_archive_error = 500
    session = _session(container)
    with pytest.raises(SandboxError, match=r"docker engine error \[500\]"):
        await session.stat_path("/workspace/dir")


@pytest.mark.parametrize(
    ("mode", "kind"),
    [
        (0o644, "file"),
        (1 << 30 | 0o644, "file"),  # append-only
        (1 << 23 | 0o755, "file"),  # setuid
        (1 << 31 | 0o755, "directory"),
        (1 << 25 | 0o644, "other"),  # a named pipe
        (1 << 24 | 0o644, "other"),  # a socket
        (1 << 26 | 0o644, "other"),  # a device
        (1 << 26 | 1 << 21 | 0o644, "other"),  # a character device
        (1 << 19 | 0o644, "other"),  # irregular
    ],
)
async def test_stat_path_reads_the_kind_from_the_go_mode_bits(mode: int, kind: str) -> None:
    container = bare_container()
    stat = {"name": "entry", "size": 0, "mode": mode, "mtime": "", "linkTarget": ""}
    container.archive_response = lambda _path: FakeArchiveResponse(stat, b"")  # type: ignore[method-assign]
    session = _session(container)
    assert await session.stat_path("/workspace/entry") == PathEntry(kind, None)  # type: ignore[arg-type]


# -- a read at the resolved path, as the workspace holds it at read time --------------------------


async def test_get_file_engine_error_is_typed() -> None:
    container = bare_container()
    container.get_archive_error = 500
    session = _session(container)
    with pytest.raises(SandboxError, match="docker engine error"):
        await session.get_file("/workspace/note.txt")


async def test_get_file_reads_a_file_s_bytes_in_one_archive_request() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = b"bytes"
    session = _session(container)
    assert await session.get_file("/workspace/note.txt") == b"bytes"
    (read,) = container.docker.responses
    assert (read.body_read, read.closed) == (True, True)


async def test_get_file_of_a_file_now_a_directory_is_a_directory_unread() -> None:
    container = bare_container()
    container.files["/workspace/note.txt"] = None
    session = _session(container)
    with pytest.raises(SandboxIsADirectoryError, match=r"^path '/workspace/note.txt' is a directory$"):
        await session.get_file("/workspace/note.txt")
    (response,) = container.docker.responses
    assert (response.body_read, response.closed) == (False, True)


async def test_get_file_of_a_file_now_a_link_raises_unread() -> None:
    container = bare_container()
    container.links["/workspace/note.txt"] = "/workspace/x"
    session = _session(container)
    with pytest.raises(
        SandboxError,
        match=r"^sandbox path '/workspace/note.txt' is a symbolic link again: the workspace changed under the read$",
    ) as raised:
        await session.get_file("/workspace/note.txt")
    assert type(raised.value) is SandboxError
    (response,) = container.docker.responses
    assert (response.body_read, response.closed) == (False, True)


async def test_get_file_of_a_file_now_a_looping_link_raises_unread() -> None:
    container = bare_container()
    container.links["/workspace/note.txt"] = "note.txt"
    session = _session(container)
    with pytest.raises(
        SandboxError,
        match=r"^sandbox path '/workspace/note.txt' is a symbolic link again: the workspace changed under the read$",
    ) as raised:
        await session.get_file("/workspace/note.txt")
    assert type(raised.value) is SandboxError


async def test_get_file_of_a_file_whose_directory_is_now_a_file_is_a_miss() -> None:
    container = bare_container()
    container.files["/workspace/dir"] = b"now a file"
    session = _session(container)
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("/workspace/dir/in.txt")
    assert raised.value.path == "/workspace/dir/in.txt"


async def test_get_file_of_a_file_now_removed_is_a_miss() -> None:
    session = _session(bare_container())
    with pytest.raises(SandboxFileNotFoundError) as raised:
        await session.get_file("/workspace/note.txt")
    assert raised.value.path == "/workspace/note.txt"
