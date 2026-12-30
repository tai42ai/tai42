"""A namespace holder for a host that makes no namespace a session could run in: ``fake_holder.py <bin> <plan>``.

It speaks the holder's protocol — the rule door, the report, the wait to be kept — and serves the
door with the holder's own loop. In place of the session's root it registers, under the id of a bare
user namespace of its own, where each of the session's paths lies on the host, which the stand-in
``nsenter`` maps a command's paths by. A ``holder-report`` file in ``<bin>`` is reported in place of
ready.
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import sys
from pathlib import Path

from tai42_sandbox_local.holder import (
    KEEP,
    READY,
    RESULT_FIFO,
    RULES_FIFO,
    HolderPlan,
    serve,
)
from tai42_sandbox_local.session_root import PRIVATE_DIR_MOUNT, PRIVATE_TMP_MOUNT

_CLONE_NEWUSER = 0x10000000

_PRIVATE_MOUNTS = {PRIVATE_TMP_MOUNT: "tmp", PRIVATE_DIR_MOUNT: "platform"}


def main(bin_directory: Path, plan: HolderPlan) -> int:
    compute = Path(plan.compute_directory)
    rules, result = (os.open(compute / name, os.O_RDWR | os.O_CLOEXEC) for name in (RULES_FIFO, RESULT_FIFO))
    with open(bin_directory / "holders.log", "a") as log:
        log.write(f"{os.getpid()}\n")
    if (bin_directory / "holder-hangs").exists():
        signal.pause()
    if (bin_directory / "holder-crashes").exists():
        print("Traceback: the holder crashed", file=sys.stderr, flush=True)
        return 1
    report = bin_directory / "holder-report"
    if report.exists():
        print(report.read_text().strip(), flush=True)
        return 1
    private = {mount: compute / f"fake-private-{name}" for mount, name in _PRIVATE_MOUNTS.items()}
    for directory in private.values():
        directory.mkdir()
    paths = {disk.target: disk.source for disk in plan.root.disks} | {
        mount: str(directory) for mount, directory in private.items()
    }
    if ctypes.CDLL(None, use_errno=True).unshare(_CLONE_NEWUSER) != 0:
        print(f"make the namespaces: errno {ctypes.get_errno()}", flush=True)
        return 1
    identity = os.readlink("/proc/self/ns/user")
    (bin_directory / "entered").mkdir(exist_ok=True)
    (bin_directory / "entered" / str(os.getpid())).touch()
    (bin_directory / "sessions").mkdir(exist_ok=True)
    (bin_directory / "sessions" / identity).write_text(json.dumps({"holder": os.getpid(), "paths": paths}))
    os.chdir(compute)
    print(READY, flush=True)
    if sys.stdin.readline() != f"{KEEP}\n":
        return 0
    woken, _wake = os.pipe2(os.O_CLOEXEC)
    serve(rules, result, woken, plan)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), HolderPlan.from_argument(sys.argv[2])))
