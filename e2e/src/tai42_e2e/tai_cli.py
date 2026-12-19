"""Running the real ``tai`` console script against a booted server, as an operator drives it.

Auth rides ``TAI_API_KEY`` (the CLI's env-var key path); a clean child env (venv-first PATH, no inherited config) and
a neutral cwd keep the invocation reproducible: the CLI's boot ``.env`` load finds no ``.env`` there, so only
``--server`` and the key resolve. The cwd is the child's home too, so what the CLI keeps between runs stays there.
"""

from __future__ import annotations

import contextlib
import os
import pty
import signal
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

from tai42_e2e.binaries import tai_bin
from tai42_e2e.waiting import wait_for

#: How long a command is given to end.
_COMMAND_SECONDS = 90.0

#: How long a running command's next line is waited for.
_PRINTED_SECONDS = 30.0


def _invocation(
    origin: str, token: str, cwd: Path, args: tuple[str, ...], *, json_flag: bool, tai: Path | None = None
) -> tuple[list[str], dict[str, str]]:
    """The argv and the environment of ``tai --server <origin> [--json] <args...>`` as ``token``'s caller."""
    binary = Path(tai_bin()) if tai is None else tai
    env = {
        "PATH": os.pathsep.join([str(binary.parent), "/usr/local/bin", "/usr/bin", "/bin"]),
        "HOME": str(cwd),
        "TAI_API_KEY": token,
    }
    return [str(binary), "--server", origin, *(["--json"] if json_flag else []), *args], env


def run_tai(
    origin: str,
    token: str,
    cwd: Path,
    *args: str,
    json_flag: bool = True,
    tai: Path | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``tai --server <origin> [--json] <args...>`` as ``token``'s caller, in ``cwd``, to its end.

    ``tai`` is the console script run, the active venv's by default; its own directory leads PATH. ``stdin`` is the
    text piped to it.
    """
    argv, env = _invocation(origin, token, cwd, args, json_flag=json_flag, tai=tai)
    return subprocess.run(
        argv, env=env, cwd=str(cwd), input=stdin, capture_output=True, text=True, timeout=_COMMAND_SECONDS
    )


class RunningTai:
    """A ``tai`` command still running, a terminal on its stdin."""

    def __init__(self, process: subprocess.Popen[bytes], terminal: int, stdout: Path, stderr: Path) -> None:
        """Drive ``process``, its terminal's other end ``terminal``, its output written to the two files."""
        self._process = process
        self._terminal = terminal
        self._stdout = stdout
        self._stderr = stderr

    def printed(self) -> str:
        """What the command printed on stdout so far."""
        return self._stdout.read_text()

    def wait_printed(self, text: str) -> None:
        """Wait until the command printed ``text`` on stdout."""

        def seen() -> bool:
            if text in self.printed():
                return True
            assert self._process.poll() is None, f"tai ended before it printed {text!r}: {self._said()}"
            return False

        wait_for(seen, deadline=_PRINTED_SECONDS, message=lambda: f"tai never printed {text!r}: {self._said()}")

    def type_line(self, line: str) -> None:
        """Type ``line`` and Enter at the command's terminal."""
        os.write(self._terminal, f"{line}\n".encode())

    def interrupt(self) -> None:
        """Send the command what one Ctrl-C sends it."""
        self._process.send_signal(signal.SIGINT)

    def ended(self) -> subprocess.CompletedProcess[str]:
        """The command's end, waited for: its exit code and all it printed."""
        code = self._process.wait(timeout=_COMMAND_SECONDS)
        return subprocess.CompletedProcess(self._process.args, code, self.printed(), self._stderr.read_text())

    def _said(self) -> str:
        return f"stdout {self.printed()!r}, stderr {self._stderr.read_text()!r}"


@contextlib.contextmanager
def running_tai(origin: str, token: str, cwd: Path, *args: str, json_flag: bool = False) -> Iterator[RunningTai]:
    """Run the command as :func:`run_tai` does, at a terminal, and drive it while it runs; killed with the block."""
    argv, env = _invocation(origin, token, cwd, args, json_flag=json_flag)
    printed = Path(tempfile.mkdtemp(prefix="tai-printed-", dir=cwd))
    stdout, stderr = printed / "stdout", printed / "stderr"
    terminal, stdin = pty.openpty()
    try:
        with stdout.open("wb") as out, stderr.open("wb") as err:
            try:
                process = subprocess.Popen(argv, env=env, cwd=str(cwd), stdin=stdin, stdout=out, stderr=err)
            finally:
                os.close(stdin)
        with process:
            try:
                yield RunningTai(process, terminal, stdout, stderr)
            finally:
                process.kill()
    finally:
        os.close(terminal)


__all__ = ["RunningTai", "run_tai", "running_tai"]
