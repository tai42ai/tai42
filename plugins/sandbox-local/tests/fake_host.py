"""The host's tools as the provider runs them, on a host that makes no namespace a session could run in.

``unshare`` starts :mod:`fake_holder` in its place and ``nsenter`` runs the command on the host, each
of the session's paths among its directory and its arguments mapped to where the holder registered
it, and fails as ``setpriv`` fails a command it cannot run; ``pwd`` and ``mktemp``, found first on a
session's ``PATH``, print the session's paths, ``mktemp`` making its file under the session's ``/tmp``,
as a command in the session reads them; ``cat``, found there too, leaves out each ``/proc/<pid>`` path of a
process outside the session — its holder and every command entered into it — as the ``/proc`` of the session's
pid namespace holds none, and leaves the path of a process that is gone to the host's ``cat``, which fails it.
As a pid namespace ends with its first process, ``unshare`` kills the process group of every command entered into
its holder's session once the holder ends, and drops the record of them the holder made; ``nsenter`` refuses a
session whose record is dropped.
A ``SIGTERM`` to ``unshare`` kills its holder; ``unshare`` is sent one when the thread that started
it ends, and ends at once where the process that wrote the tools did not start it: a kept holder
outlives no test run, though it outlives the worker in the product.
``python3 -m venv`` makes a ``python3`` whose ``-m pip install``, past its destination options, installs
each package as a command of its name beside it, and ``npm`` does the same under its prefix; the package
``broken`` fails its install, and ``hanging`` never ends it.
``python3 -c`` only records its run.
``pasta`` and both restores record what they were given; each fails where its ``*-fails`` file
stands in the tools' directory. That the real tools make, enter and confine the namespaces is shown
where they can be made.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tai42_kit.time_testing import poll_until_blocking

_HOLDER = Path(__file__).with_name("fake_holder.py")

_UNSHARE = """
import ctypes, fcntl, json, os, signal, subprocess, sys
child = None
ending = []
def end(_signal, _frame):
    ending.append(True)
    if child is not None:
        child.kill()
signal.signal(signal.SIGTERM, end)
libc = ctypes.CDLL(None)
libc.prctl(1, signal.SIGTERM)
if os.getppid() != STARTER:
    sys.exit(1)
with open(BIN / "unshares.log", "a") as log:
    log.write(f"{os.getpid()}\\n")
with open(BIN / "unshare.log", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
holder = sys.argv[sys.argv.index("--") + 1 :]
child = subprocess.Popen(
    [sys.executable, HOLDER, str(BIN), holder[-1]], preexec_fn=lambda: libc.prctl(1, signal.SIGKILL)
)
if ending:
    child.kill()
returncode = child.wait()
entered = BIN / "entered" / str(child.pid)
try:
    record = os.open(entered, os.O_RDONLY)
except FileNotFoundError:
    sys.exit(returncode % 256)
fcntl.flock(record, fcntl.LOCK_EX)
with os.fdopen(record) as groups:
    for group in groups.read().split():
        try:
            os.killpg(int(group), signal.SIGKILL)
        except ProcessLookupError:
            pass
    entered.unlink()
sys.exit(returncode % 256)
"""

_NSENTER = """
import fcntl, json, os, sys
options = sys.argv[1 : sys.argv.index("--")]
rest = sys.argv[sys.argv.index("--") + 1 :]
command = rest[rest.index("--") + 1 :]
option = dict(argument[2:].partition("=")[::2] for argument in options)
def ended():
    print("nsenter: reassociate to namespaces failed: Invalid argument", file=sys.stderr)
    sys.exit(1)
try:
    session = json.loads((BIN / "sessions" / os.readlink(option["user"])).read_text())
    record = os.open(BIN / "entered" / str(session["holder"]), os.O_WRONLY | os.O_APPEND)
except FileNotFoundError:
    ended()
# Under the record's lock, so ``unshare`` either reads this process group and kills it, or has dropped the record.
fcntl.flock(record, fcntl.LOCK_EX)
if os.fstat(record).st_nlink == 0:
    ended()
os.write(record, f"{os.getpgrp()}\\n".encode())
os.close(record)
paths = session["paths"]
def mapped(path):
    for view in sorted(paths, key=len, reverse=True):
        if path == view or path.startswith(view.rstrip("/") + "/"):
            return paths[view] + path[len(view):]
    return path
try:
    os.chdir(mapped(option["wdns"]))
except OSError as error:
    print(f"nsenter: cannot open current working directory: {error}", file=sys.stderr)
    sys.exit(1)
# Python's own start coerces a C locale into LC_CTYPE (PEP 538); the command gets the env this tool was given.
if "LANG" not in os.environ and "LC_ALL" not in os.environ:
    os.environ.pop("LC_CTYPE", None)
try:
    os.execvp(command[0], [mapped(argument) for argument in command])
except OSError as error:
    print(f"setpriv: failed to execute {command[0]}: {error.strerror}", file=sys.stderr)
    sys.exit(127 if isinstance(error, FileNotFoundError) else 126)
"""

# What a command in a session reads of its own paths: the session's path a host path stands for.
_SESSION_VIEW = """
import json, os
def _registered():
    for registered in (BIN / "sessions").iterdir():
        yield json.loads(registered.read_text())["paths"]
def _under(path, host):
    return path == host or path.startswith(host.rstrip("/") + "/")
def as_seen(path):
    pairs = [(view, host) for paths in _registered() for view, host in paths.items()]
    for view, host in sorted(pairs, key=lambda pair: len(pair[1]), reverse=True):
        if _under(path, host):
            return view if path == host else view.rstrip("/") + path[len(host.rstrip("/")) :]
    return path
def session_paths(path):
    for paths in _registered():
        if any(_under(path, host) for host in paths.values()):
            return paths
    raise SystemExit(f"no session holds {path}")
"""

_PWD = """
print(as_seen(os.getcwd()))
"""

# The host's own tool of a name: the first on ``PATH`` past the stand-ins.
_HOST_TOOL = """
import os, shutil
def host_tool(name):
    places = os.pathsep.join(place for place in os.environ["PATH"].split(os.pathsep) if place != str(BIN))
    return shutil.which(name, path=places)
"""

_MKTEMP = """
import subprocess, sys
made = subprocess.run(
    [host_tool("mktemp"), *sys.argv[1:]],
    env={**os.environ, "TMPDIR": session_paths(os.getcwd())["/tmp"]},
    capture_output=True,
    text=True,
)
sys.stderr.write(made.stderr)
if made.stdout:
    print(as_seen(made.stdout.removesuffix("\\n")))
sys.exit(made.returncode)
"""

_CAT = """
import os, sys
def session_groups():
    own = str(os.getpgrp())
    for entered in (BIN / "entered").iterdir():
        try:
            groups = entered.read_text().split()
        except FileNotFoundError:
            # Its session ended since the listing, and ``unshare`` dropped its record.
            continue
        if own in groups:
            return int(entered.name), {int(group) for group in groups}
    raise SystemExit(f"cat: no session entered process group {own}")
def in_session(argument, session):
    parts = argument.split("/")
    if len(parts) < 3 or parts[:2] != ["", "proc"] or not parts[2].isdigit():
        return True
    holder, groups = session
    try:
        return int(parts[2]) == holder or os.getpgid(int(parts[2])) in groups
    except ProcessLookupError:
        return True
arguments = sys.argv[1:]
if any(argument.startswith("/proc/") for argument in arguments):
    session = session_groups()
    arguments = [argument for argument in arguments if in_session(argument, session)]
    if not arguments:
        sys.exit(0)
os.execv(host_tool("cat"), ["cat", *arguments])
"""

_RESTORE = """
import sys
data = sys.stdin.read()
if (BIN / "iptables-fails").exists():
    print("RESTORE: line 2 failed", file=sys.stderr)
    sys.exit(1)
with open("RULES", "w") as rules:
    rules.write(data)
"""

_PASTA = """
import json, sys
with open(BIN / "pasta.log", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if (BIN / "pasta-fails").exists():
    print("pasta: no network for the namespace", file=sys.stderr)
    sys.exit(1)
"""

_PYTHON = """
import json, os, sys
from pathlib import Path
with open(BIN / "python.log", "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "path": os.environ["PATH"]}) + "\\n")
if sys.argv[1] == "-c" and len(sys.argv) == 4:
    sys.exit(0)
if sys.argv[1:4] != ["-m", "venv", "--system-site-packages"] or len(sys.argv) != 5:
    print(f"python3: not a venv: {sys.argv[1:]}", file=sys.stderr)
    sys.exit(2)
venv = Path(sys.argv[4])
(venv / "bin").mkdir(parents=True)
(venv / "bin" / "python3").write_text(HEAD + PIP + INSTALL)
(venv / "bin" / "python3").chmod(0o755)
"""

# A virtual environment's ``python3 -m pip install --no-user --prefix <that environment> --target "" <package>...``,
# run as the installer below's ``<tool> install <package>...``.
_PIP = """
import json, os, sys
venv = str(Path(sys.argv[0]).parent.parent)
with open(BIN / "pip.log", "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "nousersite": os.environ.get("PYTHONNOUSERSITE")}) + "\\n")
if sys.argv[1:9] != ["-m", "pip", "install", "--no-user", "--prefix", venv, "--target", ""]:
    print(f"python3: not a pip install: {sys.argv[1:]}", file=sys.stderr)
    sys.exit(2)
sys.argv[1:9] = ["install"]
"""

# ``<tool> install [-g --prefix <prefix> --bin-links] <package>...``: each package a command of its name, in
# ``bin`` under the prefix, or beside the tool.
_INSTALL = """
import os, sys, time
from pathlib import Path
arguments = sys.argv[2:]
directory = Path(sys.argv[0]).parent
if arguments[:2] == ["-g", "--prefix"] and arguments[3:4] == ["--bin-links"]:
    directory = Path(arguments[2]) / "bin"
    arguments = arguments[4:]
directory.mkdir(parents=True, exist_ok=True)
for package in arguments:
    if package == "broken":
        print(f"ERROR: no matching distribution found for {package}", file=sys.stderr)
        sys.exit(1)
    if package == "hanging":
        (BIN / "hanging.pid").write_text(str(os.getpid()))
        time.sleep(3600)
    (directory / package).write_text("#!/bin/sh\\nexit 0\\n")
    (directory / package).chmod(0o755)
"""


_DOING_NOTHING = ""


@dataclass(frozen=True)
class FakeHost:
    """The directory of the stand-in tools, and what they recorded."""

    bin: Path

    def unshare_calls(self) -> list[list[str]]:
        """Each argv ``unshare`` was started with."""
        return _lines(self.bin / "unshare.log")

    def pasta_calls(self) -> list[list[str]]:
        """Each argv ``pasta`` was started with."""
        return _lines(self.bin / "pasta.log")

    def fail(self, tool: str) -> None:
        """Have ``tool`` (``pasta`` or ``iptables``) fail from now on."""
        (self.bin / f"{tool}-fails").touch()

    def python_calls(self) -> list[dict[str, Any]]:
        """Each run of ``python3``: its arguments, its directory and its ``PATH``."""
        if not (self.bin / "python.log").exists():
            return []
        return [json.loads(line) for line in (self.bin / "python.log").read_text().splitlines()]

    def pip_calls(self) -> list[dict[str, Any]]:
        """Each run of a virtual environment's ``python3``: its arguments and the ``PYTHONNOUSERSITE`` it ran with."""
        if not (self.bin / "pip.log").exists():
            return []
        return [json.loads(line) for line in (self.bin / "pip.log").read_text().splitlines()]

    def hanging_install(self) -> int | None:
        """The pid of the install of ``hanging`` that runs, ``None`` before one starts."""
        recorded = self.bin / "hanging.pid"
        return int(recorded.read_text()) if recorded.exists() and recorded.read_text() else None

    def holder_pids(self) -> list[int]:
        """Each holder's pid, as it started."""
        if not (self.bin / "holders.log").exists():
            return []
        return [int(line) for line in (self.bin / "holders.log").read_text().split()]

    def end_holders(self) -> None:
        """End every holder that still runs, and return once each ``unshare`` that started one has ended."""
        if not (self.bin / "unshares.log").exists():
            return
        unshares = [int(line) for line in (self.bin / "unshares.log").read_text().split()]
        for pid in unshares:
            if not self._runs_a_tool(pid):
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
        poll_until_blocking(lambda: not any(self._runs_a_tool(pid) for pid in unshares))

    def _runs_a_tool(self, pid: int) -> bool:
        """Whether process ``pid`` runs one of these tools: a process that ended reads no command line."""
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            return False
        return any(argument.startswith(bytes(self.bin) + b"/") for argument in argv)

    def holder_hangs(self) -> None:
        """Have every holder wait for ever before it reports."""
        (self.bin / "holder-hangs").touch()

    def holder_crashes(self) -> None:
        """Have every holder end with a line on its stderr before it reports."""
        (self.bin / "holder-crashes").touch()

    def holder_reports(self, line: str) -> None:
        """Have every holder report ``line`` in place of ready."""
        (self.bin / "holder-report").write_text(line)


def install_fake_tools(directory: Path) -> FakeHost:
    """Write every tool the provider runs into ``directory``."""
    directory.mkdir(parents=True, exist_ok=True)
    tools = {
        "unshare": _UNSHARE,
        "nsenter": _NSENTER,
        "setpriv": _DOING_NOTHING,
        "pivot_root": _DOING_NOTHING,
        "ip": _DOING_NOTHING,
        "iptables-restore": _RESTORE.replace("RESTORE", "iptables-restore").replace("RULES", "rules.v4"),
        "ip6tables-restore": _RESTORE.replace("RESTORE", "ip6tables-restore").replace("RULES", "rules.v6"),
        "pasta": _PASTA,
        "python3": _PYTHON,
        "npm": _INSTALL,
        "pwd": _SESSION_VIEW + _PWD,
        "mktemp": _SESSION_VIEW + _HOST_TOOL + _MKTEMP,
        "cat": _HOST_TOOL + _CAT,
    }
    for name, body in tools.items():
        tool = directory / name
        head = f"#!{sys.executable} -S\nfrom pathlib import Path\n"
        head += f"BIN = Path({str(directory)!r})\nHOLDER = {str(_HOLDER)!r}\nSTARTER = {os.getpid()}\n"
        if name == "python3":
            head += f"HEAD = {head!r}\nPIP = {_PIP!r}\nINSTALL = {_INSTALL!r}\n"
        tool.write_text(head + body)
        tool.chmod(0o755)
    return FakeHost(bin=directory)


def _lines(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]
