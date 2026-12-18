"""An argv run under a seccomp filter whose ``kill(2)`` fails with EPERM, whatever the caller's uid and capabilities.

The host needs libseccomp.
"""

from __future__ import annotations

import sys

# The status the launcher exits with where it cannot set its filter up: one no kill script gives,
# so a broken launcher fails its test, its cause on the launcher's stderr.
_LAUNCH_FAILED = 125

_REFUSE_KILL_THEN_EXEC = f"""\
import ctypes, ctypes.util, errno, os, sys, traceback

SCMP_ACT_ALLOW = 0x7FFF0000
SCMP_ACT_ERRNO_EPERM = 0x00050000 | errno.EPERM
NR_SCMP_ERROR = -1


def refuse_kill():
    path = ctypes.util.find_library("seccomp")
    if path is None:
        raise OSError("libseccomp is not found")
    lib = ctypes.CDLL(path)
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(SCMP_ACT_ALLOW)
    if not ctx:
        raise OSError("seccomp_init failed")
    nr = lib.seccomp_syscall_resolve_name(b"kill")
    if nr == NR_SCMP_ERROR:
        raise OSError("seccomp_syscall_resolve_name cannot resolve kill")
    # seccomp_rule_add is variadic: each argument carries its C type, and no argument filter follows.
    rc = lib.seccomp_rule_add(
        ctypes.c_void_p(ctx), ctypes.c_uint32(SCMP_ACT_ERRNO_EPERM), ctypes.c_int(nr), ctypes.c_uint(0)
    )
    if rc != 0:
        raise OSError(-rc, "seccomp_rule_add failed: " + os.strerror(-rc))
    rc = lib.seccomp_load(ctx)
    if rc != 0:
        raise OSError(-rc, "seccomp_load failed: " + os.strerror(-rc))


try:
    refuse_kill()
except BaseException:
    traceback.print_exc()
    sys.stderr.flush()
    os._exit({_LAUNCH_FAILED})
os.execvp(sys.argv[1], sys.argv[1:])
"""


def argv_refusing_kill(argv: list[str]) -> list[str]:
    """``argv`` run under the filter: every ``kill(2)`` it or a process it starts makes fails with EPERM."""
    return [sys.executable, "-c", _REFUSE_KILL_THEN_EXEC, *argv]
