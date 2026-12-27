"""The environment channels of a session's execs: the base-env file and each exec's environment block.

A session's environment reaches a command through two channels, neither of them an argument or the compute's own
environment. The base-env file, in the compute's private directory, holds the session's ``HOME``, ``spec.env`` and,
where its prepared environment is mounted, that environment's command directories ahead on ``PATH``; it is written once
the compute is up, through the stdin of :func:`base_env_write_command`. An exec's own overlay is a
block at the front of the exec's stdin. Both are ``export NAME='value'`` lines, quoted for a POSIX shell.

Every exec runs as :func:`wrap_exec`'s command: it reads the block, sources the file, evaluates the block, so an
overlay key wins over the file's, and becomes the command by ``exec``, in the same process, session and process
group; a line the shell refuses, or one of a name whose value the shell keeps for itself, fails the exec with exit
126, the command not run. The stdin it is handed is the
block, :data:`ENV_BLOCK_END`, then the command's own stdin; with an empty block, the command's own stdin alone. It
needs ``sh`` and ``dd`` in the image.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from pydantic import SecretStr
from tai42_contract.sandbox import SandboxRefusedError, SandboxSpecRejectedError

# The base-env file's name in the compute's private directory.
_BASE_ENV_FILE_NAME = "tai-env"

# What follows a non-empty block on the exec's stdin, by which the wrapper knows the block arrived whole.
_END_MARK = "tai-exec-env-end"
ENV_BLOCK_END = f"{_END_MARK}\n".encode()

_WRAPPER_NAME = "tai-exec"

# ``$1`` is the base-env file, ``$2`` the block's length, the command follows. The block is read before the file is
# sourced, so ``dd`` is found on the compute's own PATH; ``dd`` a byte at a time takes nothing of the command's stdin,
# as ``head -c`` may. The block and the file's path stay in positional parameters, which no ``export`` line can write.
# An ``export`` the shell refuses, of a name it holds read-only, ends the shell that runs it, so the file and the block
# are first set in a subshell, whose end is the wrapper's own failure. There each ``export`` is also looked at once
# done: a shell takes one of some names of its own without an error, then drops the value (bash's ``GROUPS``) or reads
# its own in its place (``RANDOM``). It is read twice, as a random one may be the given one once; where the name read
# as the given value before, the shell's own list of what it exports tells whether it is handed on. Bash counts its
# ``SHLVL`` down as it becomes the command.
EXEC_WRAPPER = f"""\
if [ "$2" -gt 0 ]; then
  b=$(dd bs=1 count="$2" 2>/dev/null) || {{ echo "$0: cannot read the environment block" >&2; exit 126; }}
  m=$(dd bs=1 count={len(ENV_BLOCK_END)} 2>/dev/null)
  [ "$m" = "{_END_MARK}" ] || {{ echo "$0: the environment block did not arrive whole" >&2; exit 126; }}
else b=; fi
set -- "$b" "$@"
( set_given() {{
    set -- "$1" "${{1%%=*}}" "${{1#*=}}"
    eval "[ \\"\\$$2\\" = \\"\\$3\\" ]" && set -- "$@" already
    export "$1"
    eval "[ \\"\\$$2\\" = \\"\\$3\\" ] && [ \\"\\$$2\\" = \\"\\$3\\" ]" || kept "$2"
    [ -z "$4" ] || case "$(export -p)" in *"export $2="*) ;; *) kept "$2" ;; esac
    [ "$2" != SHLVL ] || [ -z "$BASH_VERSION" ] || kept "$2"
  }}
  kept() {{ echo "$0: the shell keeps $1 for itself" >&2; exit 126; }}
  alias export=set_given
  . "$2" && eval "$1" ) || {{ echo "$0: cannot set the environment" >&2; exit 126; }}
. "$2"
eval "$1"
shift 3
exec "$@"
"""

_WRAPPER_COMMAND = ("sh", "-c", EXEC_WRAPPER, _WRAPPER_NAME)

# A name ``export`` takes.
_SHELL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True, slots=True)
class UnwrappedExec:
    """What :func:`wrap_exec` was given, read back from its command."""

    env_file: str
    block_length: int
    argv: list[str]


def wrap_exec(argv: Sequence[str], *, env_file: str, block_length: int) -> list[str]:
    """The command that runs ``argv`` under the base-env file ``env_file`` and a block of ``block_length`` bytes.

    An empty ``argv`` is refused: the shell would exit 0 having run nothing.
    """
    if not argv:
        raise SandboxRefusedError("the exec names no command")
    return [*_WRAPPER_COMMAND, env_file, str(block_length), *argv]


def unwrap_exec(argv: Sequence[str]) -> UnwrappedExec | None:
    """What ``argv`` wraps, or ``None`` where it is no command of :func:`wrap_exec`."""
    own = len(_WRAPPER_COMMAND)
    if tuple(argv[:own]) != _WRAPPER_COMMAND:
        return None
    env_file, block_length, *command = argv[own:]
    return UnwrappedExec(env_file=env_file, block_length=int(block_length), argv=command)


def block_stdin(block: bytes) -> bytes:
    """What stands before the command's own stdin on the stdin of an exec of ``block``."""
    return block + ENV_BLOCK_END if block else b""


def env_block(env: Mapping[str, SecretStr]) -> bytes:
    """An exec's overlay ``env`` as its block, empty where ``env`` is; what no block can carry is refused."""
    _check_env(env, refusal=SandboxRefusedError)
    return _export_lines(env)


def check_spec_env(env: Mapping[str, SecretStr]) -> None:
    """Refuse a spec's ``env`` whose name is no shell variable name or whose value no shell holds, never by value.

    A name the image's ``sh`` holds read-only passes; it fails each exec as the wrapper's own failure.
    """
    _check_env(env, refusal=SandboxSpecRejectedError)


def base_env_path(private_dir_path: str) -> str:
    """The base-env file's path in the compute whose private directory is ``private_dir_path``."""
    return posixpath.join(private_dir_path, _BASE_ENV_FILE_NAME)


def base_env_file(env: Mapping[str, SecretStr], *, home_path: str, path_entries: Sequence[str] = ()) -> bytes:
    """The base-env file's content: ``HOME`` at ``home_path``, then the spec's ``env``, whose own ``HOME`` wins.

    ``path_entries``, where given, go ahead of the ``PATH`` the file is sourced under, the spec's own included.
    """
    exported = {"HOME": SecretStr(home_path), **env}
    check_spec_env(exported)
    content = _export_lines(exported)
    if path_entries:
        # An empty PATH takes no trailing ':', which a shell would read as the current directory.
        content += f'export PATH={_quoted(":".join(path_entries))}"${{PATH:+:$PATH}}"\n'.encode()
    return content


def base_env_write_command(path: str) -> list[str]:
    """The command that writes its stdin to the base-env file at ``path``, readable by the exec's user alone."""
    return ["sh", "-c", 'umask 077 && cat > "$1"', _BASE_ENV_FILE_NAME, path]


def _check_env(env: Mapping[str, SecretStr], *, refusal: type[SandboxRefusedError]) -> None:
    for name, value in env.items():
        if _SHELL_NAME_RE.fullmatch(name) is None:
            raise refusal(f"env name {name} is not a shell variable name")
        if not _is_shell_text(value.get_secret_value()):
            raise refusal(f"the value of env name {name} is not UTF-8 text free of NUL bytes")


def _is_shell_text(value: str) -> bool:
    """Whether a shell can hold ``value``: it drops a NUL byte silently, and a lone surrogate has no UTF-8 form."""
    try:
        return b"\0" not in value.encode()
    except UnicodeEncodeError:
        return False


def _export_lines(env: Mapping[str, SecretStr]) -> bytes:
    return "".join(f"export {name}={_quoted(value.get_secret_value())}\n" for name, value in env.items()).encode()


def _quoted(value: str) -> str:
    """``value`` single-quoted for a POSIX shell, the quotes there whatever it holds."""
    return "'" + value.replace("'", "'\\''") + "'"
