"""The environment channels under a real shell: the wrapper, the base-env file, the block, and what each refuses."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import SandboxRefusedError, SandboxSpecRejectedError

from tai42_kit.sandbox.environment import path_entries
from tai42_kit.sandbox.exec_channels import (
    base_env_file,
    base_env_path,
    base_env_write_command,
    block_stdin,
    check_spec_env,
    env_block,
    unwrap_exec,
    wrap_exec,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from .host_tools import host_tool

# Prints what the command was given: its pid, its arguments, its environment and its stdin.
_REPORT = """
import json, os, sys
print(json.dumps([os.getpid(), os.getpgid(0), sys.argv[1:], dict(os.environ), sys.stdin.buffer.read().decode()]))
"""
_REPORTING = [sys.executable, "-I", "-c", _REPORT]

# The wrapper's own line after the shell's, where the base-env file or the block cannot be set.
_ENVIRONMENT_REFUSED = b"tai-exec: cannot set the environment\n"

# A value with everything a shell reads: quotes, expansions, newlines, a trailing one among them.
_HARD_VALUE = 'it\'s "$HOME" `id` \\ $(id)\n  ü;&|\n'


def _env(**values: str) -> dict[str, SecretStr]:
    return {name: SecretStr(value) for name, value in values.items()}


def _run(argv: list[str], *, path: str, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, input=stdin, env={"PATH": path}, capture_output=True, timeout=WAIT_TIMEOUT_S)


class _Exec:
    """Wrapped execs over one base-env file, written as a compute's is."""

    def __init__(
        self, private_dir: Path, image_path: str, env: dict[str, SecretStr], *, entries: tuple[str, ...] = ()
    ) -> None:
        self.file = Path(base_env_path(str(private_dir)))
        self._image_path = image_path
        content = base_env_file(env, home_path="/home/u", path_entries=entries)
        written = _run(base_env_write_command(str(self.file)), path=image_path, stdin=content)
        assert (written.returncode, written.stdout, written.stderr) == (0, b"", b"")

    def run(
        self, argv: list[str], *, overlay: dict[str, SecretStr] | None = None, stdin: bytes = b""
    ) -> subprocess.CompletedProcess[bytes]:
        block = env_block(overlay or {})
        command = wrap_exec(argv, env_file=str(self.file), block_length=len(block))
        return _run(command, path=self._image_path, stdin=block_stdin(block) + stdin)

    def report(
        self, *args: str, overlay: dict[str, SecretStr] | None = None, stdin: bytes = b""
    ) -> tuple[list[str], dict[str, str], str]:
        done = self.run([*_REPORTING, *args], overlay=overlay, stdin=stdin)
        assert (done.returncode, done.stderr) == (0, b"")
        _, _, argv, env, read = json.loads(done.stdout)
        return argv, env, read


def test_a_command_gets_home_the_spec_s_env_and_the_overlay_over_both(tmp_path: Path, image_path: str) -> None:
    execs = _Exec(tmp_path, image_path, _env(BASE="base", BOTH="base", HARD=_HARD_VALUE))
    argv, env, stdin = execs.report("one two", "*", overlay=_env(BOTH="overlay", HARDER=_HARD_VALUE), stdin=b"in\n")
    assert argv == ["one two", "*"]
    assert (env["HOME"], env["BASE"], env["BOTH"]) == ("/home/u", "base", "overlay")
    assert env["HARD"] == env["HARDER"] == _HARD_VALUE
    assert stdin == "in\n"


@pytest.mark.parametrize("overlaid", [False, True], ids=["by-the-spec", "by-the-overlay"])
def test_a_given_home_wins_over_the_session_s(tmp_path: Path, image_path: str, overlaid: bool) -> None:
    given = _env(HOME="/given")
    execs = _Exec(tmp_path, image_path, {} if overlaid else given)
    _, env, _ = execs.report(overlay=given if overlaid else None)
    assert env["HOME"] == "/given"


def test_an_exec_with_no_overlay_hands_the_command_its_whole_stdin(tmp_path: Path, image_path: str) -> None:
    _, _, stdin = _Exec(tmp_path, image_path, {}).report(stdin=b"tai-exec-env-end\nrest")
    assert stdin == "tai-exec-env-end\nrest"


def test_the_block_takes_nothing_of_the_command_s_stdin(tmp_path: Path, image_path: str) -> None:
    body = b"x" * 100_000
    _, _, stdin = _Exec(tmp_path, image_path, {}).report(overlay=_env(KEY="v"), stdin=body)
    assert stdin.encode() == body


def test_the_wrapper_s_own_names_reach_the_command_and_change_nothing_of_the_wrapper(
    tmp_path: Path, image_path: str
) -> None:
    own = _env(b="file", m="file", n="9", IFS="/", PATH="/nope")
    _, env, stdin = _Exec(tmp_path, image_path, own).report(overlay=_env(b="block"), stdin=b"in")
    assert (env["b"], env["m"], env["n"], env["IFS"], env["PATH"]) == ("block", "file", "9", "/", "/nope")
    assert stdin == "in"


def test_the_command_is_found_on_the_path_its_environment_sets(tmp_path: Path, image_path: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "own-command").write_text("#!/bin/sh\necho found\n")
    (bin_dir / "own-command").chmod(0o755)
    done = _Exec(tmp_path, image_path, {}).run(["own-command"], overlay=_env(PATH=str(bin_dir)))
    assert (done.returncode, done.stdout) == (0, b"found\n")


def test_the_command_takes_the_wrapper_s_process_and_its_exit_is_the_exec_s(tmp_path: Path, image_path: str) -> None:
    execs = _Exec(tmp_path, image_path, {})
    command = wrap_exec(_REPORTING, env_file=str(execs.file), block_length=0)
    with subprocess.Popen(
        command,
        env={"PATH": image_path},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        start_new_session=True,
    ) as started:
        out, _ = started.communicate(timeout=WAIT_TIMEOUT_S)
    pid, group, *_ = json.loads(out)
    assert (pid, group) == (started.pid, started.pid)
    assert execs.run(["sh", "-c", "exit 7"]).returncode == 7
    assert execs.run(["no-such-command"]).returncode == 127


@pytest.mark.parametrize(
    "arrived", [b"", b"export KEY=", b"export KEY='secret'\n", b"export KEY='secret'\ntai-exec-en"]
)
def test_a_block_that_did_not_arrive_whole_fails_the_exec_and_runs_nothing(
    tmp_path: Path, image_path: str, arrived: bytes
) -> None:
    execs = _Exec(tmp_path, image_path, {})
    length = len(env_block(_env(KEY="secret")))
    done = _run(
        wrap_exec(["echo", "ran"], env_file=str(execs.file), block_length=length), path=image_path, stdin=arrived
    )
    assert (done.returncode, done.stdout) == (126, b"")
    assert done.stderr == b"tai-exec: the environment block did not arrive whole\n"


def test_an_image_with_no_dd_fails_the_exec_and_runs_nothing(tmp_path: Path) -> None:
    execs = _Exec(tmp_path, "/usr/bin:/bin", {})
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "sh").symlink_to("/bin/sh")
    block = env_block(_env(KEY="v"))
    command = wrap_exec(["echo", "ran"], env_file=str(execs.file), block_length=len(block))
    done = _run(command, path=str(bare), stdin=block_stdin(block))
    assert (done.returncode, done.stdout) == (126, b"")
    assert done.stderr == b"tai-exec: cannot read the environment block\n"


def test_a_missing_base_env_file_fails_the_exec_and_runs_nothing(tmp_path: Path, image_path: str) -> None:
    missing = tmp_path / "gone"
    done = _run(wrap_exec(["echo", "ran"], env_file=str(missing), block_length=0), path=image_path)
    assert (done.returncode, done.stdout) == (126, b"")
    assert str(missing).encode() in done.stderr
    assert done.stderr.endswith(_ENVIRONMENT_REFUSED)


# Each POSIX ``sh`` an image may carry: bash holds read-only variables, dash and busybox hold none.
_SHELLS = {"bash": "bash", "dash": "dash", "busybox": "busybox"}


@pytest.fixture(params=list(_SHELLS))
def shell_path(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str]:
    """The param's shell name and the PATH of an image whose ``sh`` is that shell, its other commands the host's."""
    bin_dir: Path = tmp_path_factory.mktemp(f"{request.param}-sh")
    (bin_dir / "sh").symlink_to(host_tool(_SHELLS[request.param]))
    for command in ("dd", "cat", "echo"):
        (bin_dir / command).symlink_to(host_tool(command))
    return request.param, str(bin_dir)


@pytest.mark.parametrize(
    ("spec", "overlay", "name"),
    [({"UID": "5"}, {}, "UID"), ({}, {"PPID": "5"}, "PPID")],
    ids=["a-spec-name", "an-overlay-name"],
)
def test_a_name_the_image_s_sh_holds_read_only_fails_the_exec_as_the_wrapper_s_own(
    tmp_path: Path, shell_path: tuple[str, str], spec: dict[str, str], overlay: dict[str, str], name: str
) -> None:
    shell, path = shell_path
    execs = _Exec(tmp_path, path, _env(**spec))
    done = execs.run(["echo", "ran"], overlay=_env(**overlay))
    if shell == "bash":
        assert (done.returncode, done.stdout) == (126, b"")
        assert done.stderr.endswith(_ENVIRONMENT_REFUSED)
        assert f"{name}: readonly variable".encode() in done.stderr
    else:
        assert (done.returncode, done.stdout, done.stderr) == (0, b"ran\n", b"")


# The names among these each shell keeps for itself, whatever it is told to export.
_KEPT_NAMES = {"bash": {"GROUPS", "RANDOM", "SHLVL"}, "dash": set(), "busybox": {"RANDOM"}}


@pytest.mark.parametrize("overlaid", [False, True], ids=["by-the-session", "by-the-exec"])
@pytest.mark.parametrize("value", ["given", "", str(os.getgid())], ids=["a-word", "empty", "the-user-s-group"])
@pytest.mark.parametrize("name", ["GROUPS", "RANDOM", "SHLVL", "PLAIN"])
def test_a_value_the_image_s_sh_keeps_from_the_command_fails_the_exec_naming_its_variable(
    tmp_path: Path, shell_path: tuple[str, str], name: str, value: str, overlaid: bool
) -> None:
    shell, path = shell_path
    given = _env(**{name: value})
    execs = _Exec(tmp_path, path, {} if overlaid else given)
    done = execs.run([*_REPORTING], overlay=given if overlaid else None)
    if name in _KEPT_NAMES[shell]:
        assert (done.returncode, done.stdout) == (126, b"")
        assert done.stderr == f"tai-exec: the shell keeps {name} for itself\n".encode() + _ENVIRONMENT_REFUSED
    else:
        assert (done.returncode, done.stderr) == (0, b"")
        assert json.loads(done.stdout)[3][name] == value


def test_every_shell_hands_over_a_hard_value_and_the_wrapper_s_own_names(
    tmp_path: Path, shell_path: tuple[str, str]
) -> None:
    _, path = shell_path
    given = {
        "HARD": _HARD_VALUE,
        "IFS": "/",
        "set_given": "a",
        "kept": "b",
        "already": "c",
        "OPTIND": "1",
        "PATH": path,
    }
    _, env, _ = _Exec(tmp_path, path, _env(**given)).report(overlay=_env(HARD="=", DASHED="-n", BANG="!"))
    assert {name: env[name] for name in given} == {**given, "HARD": "="}
    assert (env["DASHED"], env["BANG"]) == ("-n", "!")


def test_the_base_env_file_is_its_user_s_alone(tmp_path: Path, image_path: str) -> None:
    execs = _Exec(tmp_path, image_path, _env(KEY="v"))
    assert execs.file.stat().st_mode & 0o777 == 0o600
    assert execs.file.read_bytes() == b"export HOME='/home/u'\nexport KEY='v'\n"


def test_a_base_env_file_that_cannot_be_written_fails_its_command(tmp_path: Path, image_path: str) -> None:
    written = _run(base_env_write_command(str(tmp_path / "gone" / "file")), path=image_path, stdin=b"x")
    assert written.returncode != 0


def test_no_value_of_the_environment_is_in_a_command() -> None:
    env = _env(KEY="the-secret")
    command = wrap_exec(["true"], env_file="/tmp/tai-env", block_length=len(env_block(env)))
    assert "the-secret" not in " ".join([*command, *base_env_write_command("/tmp/tai-env")])
    assert b"the-secret" in env_block(env)


def test_the_block_is_one_quoted_export_line_per_key() -> None:
    block = env_block(_env(A="plain", B="it's"))
    assert block == b"export A='plain'\nexport B='it'\\''s'\n"
    assert shlex.split(block.decode()) == ["export", "A=plain", "export", "B=it's"]
    assert env_block({}) == b""


def test_a_wrapped_command_reads_back_as_it_was_given() -> None:
    wrapped = wrap_exec(["cmd", "", "a b"], env_file="/private/tai-env", block_length=12)
    read = unwrap_exec(wrapped)
    assert read is not None
    assert (read.argv, read.env_file, read.block_length) == (["cmd", "", "a b"], "/private/tai-env", 12)


@pytest.mark.parametrize("argv", [[], ["sh", "-c", "true"], base_env_write_command("/tmp/tai-env")])
def test_a_command_that_is_no_wrapped_one_reads_back_as_none(argv: list[str]) -> None:
    assert unwrap_exec(argv) is None


def test_an_exec_of_no_command_is_refused() -> None:
    with pytest.raises(SandboxRefusedError, match=r"^the exec names no command$"):
        wrap_exec([], env_file="/tmp/tai-env", block_length=0)


_BAD_ENV = [
    pytest.param("A-B", "secret", "env name A-B is not a shell variable name", id="a-dash"),
    pytest.param("1A", "secret", "env name 1A is not a shell variable name", id="a-digit-first"),
    pytest.param("", "secret", "env name  is not a shell variable name", id="empty"),
    pytest.param("A\n", "secret", "env name A\n is not a shell variable name", id="a-trailing-newline"),
    pytest.param("É", "secret", "env name É is not a shell variable name", id="a-letter-no-shell-reads"),
    pytest.param("A;id", "secret", "env name A;id is not a shell variable name", id="a-command"),
    pytest.param(
        "KEY", "sec\0ret", "the value of env name KEY is not UTF-8 text free of NUL bytes", id="a-value-with-a-nul"
    ),
    pytest.param(
        "KEY", "sec\ud800ret", "the value of env name KEY is not UTF-8 text free of NUL bytes", id="a-lone-surrogate"
    ),
]


@pytest.mark.parametrize(("name", "value", "text"), _BAD_ENV)
def test_an_env_the_channels_cannot_carry_is_refused_by_name_and_never_by_value(
    name: str, value: str, text: str
) -> None:
    env = {"GOOD": SecretStr("v"), name: SecretStr(value)}
    with pytest.raises(SandboxRefusedError) as of_an_exec:
        env_block(env)
    assert (type(of_an_exec.value), str(of_an_exec.value)) == (SandboxRefusedError, text)
    with pytest.raises(SandboxSpecRejectedError) as of_a_spec:
        check_spec_env(env)
    assert str(of_a_spec.value) == text
    with pytest.raises(SandboxSpecRejectedError):
        base_env_file(env, home_path="/home/u")


# -- a prepared environment's commands on PATH -------------------------------------------------


def _mounted(tmp_path: Path) -> tuple[str, ...]:
    """The PATH entries of an environment mounted under ``tmp_path``, its venv holding a command that prints PATH."""
    entries = path_entries(str(tmp_path / "mount"))
    venv_bin = Path(entries[0])
    venv_bin.mkdir(parents=True)
    command = venv_bin / "tprobe"
    command.write_text('#!/bin/sh\nprintf %s "$PATH"\n')
    command.chmod(0o755)
    return entries


def test_the_entries_are_one_line_after_the_spec_s_env() -> None:
    content = base_env_file(_env(KEY="v"), home_path="/home/u", path_entries=("/m/venv/bin", "/m/node/bin"))
    assert content == (
        b"export HOME='/home/u'\nexport KEY='v'\nexport PATH='/m/venv/bin:/m/node/bin'\"${PATH:+:$PATH}\"\n"
    )
    assert base_env_file({}, home_path="/home/u") == b"export HOME='/home/u'\n"


def test_an_environment_s_command_is_found_ahead_of_the_compute_s_path(tmp_path: Path, image_path: str) -> None:
    entries = _mounted(tmp_path)
    done = _Exec(tmp_path, image_path, {}, entries=entries).run(["tprobe"])
    assert (done.returncode, done.stderr) == (0, b"")
    assert done.stdout.decode() == ":".join([*entries, image_path])


def test_the_entries_stay_ahead_of_a_path_the_spec_s_env_names(tmp_path: Path, image_path: str) -> None:
    entries = _mounted(tmp_path)
    done = _Exec(tmp_path, image_path, _env(PATH=f"/spec/bin:{image_path}"), entries=entries).run(["tprobe"])
    assert (done.returncode, done.stderr) == (0, b"")
    assert done.stdout.decode() == ":".join([*entries, "/spec/bin", image_path])


def test_an_empty_path_in_the_spec_s_env_leaves_the_entries_alone_with_no_trailing_separator(
    tmp_path: Path, image_path: str
) -> None:
    entries = _mounted(tmp_path)
    done = _Exec(tmp_path, image_path, _env(PATH=""), entries=entries).run(["tprobe"])
    assert (done.returncode, done.stderr) == (0, b"")
    assert done.stdout.decode() == ":".join(entries)


def test_an_overlay_path_replaces_the_entries_too(tmp_path: Path, image_path: str) -> None:
    entries = _mounted(tmp_path)
    execs = _Exec(tmp_path, image_path, {}, entries=entries)
    done = execs.run(["tprobe"], overlay=_env(PATH=image_path))
    assert (done.returncode, done.stdout) == (127, b"")
