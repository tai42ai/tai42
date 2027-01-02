"""The env file parsed once per file identity, and the dotenv source that serves it.

A settings construction reads its env file through :class:`TaiDotEnvSettingsSource`,
which asks :func:`read_env_file` for the file's values. The parse is cached per
absolute path and served while the file keeps its identity (device, inode, mtime,
size) and the variables its values interpolate (``${NAME}``) keep their values in
the settings env (:func:`~tai42_kit.settings.judged_env.settings_env`); any other
case parses or resolves again, so a caller sees exactly what a fresh parse returns.
A path that is not a regular file (a FIFO) is read on every call.

In the ``file`` config mode no settings construction ever reads the ``file`` provider's stored
env (``.env`` in the config dir, see :func:`~tai42_contract.config.manager.file_stored_env_path`),
whatever the working directory: the server applies the stored keys into ``os.environ`` itself,
keeping those the deployment sets, so a settings class naming that file as its env file reads
none. Every other env file is read.

Inside :func:`env_file_reads_suspended` no settings construction reads the env file at the
given path, so a block that judges an env already carrying that file's post-change contents
does not read the file's current contents over it.
"""

import os
import stat
from collections import ChainMap
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, cast, override

from dotenv.main import DotEnv
from dotenv.variables import Variable, parse_variables
from pydantic_settings import DotEnvSettingsSource
from pydantic_settings.sources.utils import parse_env_vars
from tai42_contract.config.manager import CONFIG_MODE_ENV, FILE_CONFIG_MODE, file_stored_env_path

from tai42_kit.settings.judged_env import settings_env

__all__ = [
    "DEFAULT_ENV_FILE",
    "EnvFileIdentity",
    "TaiDotEnvSettingsSource",
    "env_file_identity",
    "env_file_in_effect",
    "env_file_reads_suspended",
    "read_env_file",
]

DEFAULT_ENV_FILE: Final = ".env"

# ``(st_dev, st_ino, st_mtime_ns, st_size)``: every rewrite through ``os.replace``
# is a new inode, and an in-place edit changes the mtime or the size.
EnvFileIdentity = tuple[int, int, int, int]

_DEFAULT_ENCODING: Final = "utf8"

# The resolved paths whose reads are suspended in the current context.
_SUSPENDED_ENV_FILES: ContextVar[frozenset[str]] = ContextVar("tai42_suspended_env_files", default=frozenset())


def _resolved(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.path.expanduser(path))


@contextmanager
def env_file_reads_suspended(path: str | os.PathLike[str]) -> Iterator[None]:
    """Read the env file at ``path`` in no settings construction inside the block.

    ``path`` is resolved on entry (a relative path against the working directory, symlinks
    followed), and a settings class whose env file resolves to the same file reads no env
    file inside the block; an env file at any other path is still read. Blocks nest, each
    adding its path. The state is held in a context variable: a task created inside the
    block copies the context and so skips the file too, while a thread started with
    ``threading.Thread`` starts from an empty context and reads it, unless the interpreter
    makes threads inherit the context (``sys.flags.thread_inherit_context``).
    """
    token = _SUSPENDED_ENV_FILES.set(_SUSPENDED_ENV_FILES.get() | {_resolved(path)})
    try:
        yield
    finally:
        _SUSPENDED_ENV_FILES.reset(token)


def _stored_env_file() -> str | None:
    """The resolved stored env of the ``file`` config mode, or ``None`` under any other mode.

    The mode and the config dir are read from the settings env on every call.
    """
    env = settings_env()
    if env.get(CONFIG_MODE_ENV, FILE_CONFIG_MODE) != FILE_CONFIG_MODE:
        return None
    return _resolved(file_stored_env_path(env))


def env_file_in_effect[F: str | os.PathLike[str]](declared: F | None) -> F | None:
    """The env file a settings construction reads: ``declared``, or none when it is not read.

    ``declared`` is not read when it resolves to the ``file`` config mode's stored env, or
    when its reads are suspended (:func:`env_file_reads_suspended`).
    """
    if declared is None:
        return None
    resolved = _resolved(declared)
    if resolved == _stored_env_file() or resolved in _SUSPENDED_ENV_FILES.get():
        return None
    return declared


@dataclass(frozen=True)
class _EnvFileEntry:
    identity: EnvFileIdentity
    encoding: str
    raw_pairs: tuple[tuple[str, str | None], ...]
    # Sorted names of every ``${NAME}`` a value reads, and their values in
    # the settings env when ``values`` was resolved.
    referenced: tuple[str, ...]
    env_snapshot: tuple[str | None, ...]
    values: Mapping[str, str | None]


# One entry per absolute path: a rewrite replaces the entry, so the map never grows
# past the number of distinct env files. Plain get/set are atomic under the GIL; two
# threads missing together both parse and store identical values.
_ENV_FILE_CACHE: dict[str, _EnvFileEntry] = {}


def _identity_of(st: os.stat_result) -> EnvFileIdentity:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def env_file_identity(path: str | os.PathLike[str]) -> EnvFileIdentity | None:
    """The identity of the regular file at ``path``, or ``None`` when there is none.

    A missing path, a directory, a FIFO, or a path ``stat`` cannot reach answers
    ``None``, as ``Path.is_file()`` answers ``False`` for each.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return _identity_of(st)


def _snapshot(referenced: tuple[str, ...]) -> tuple[str | None, ...]:
    env = settings_env()
    return tuple(env.get(name) for name in referenced)


def _resolve(raw_pairs: Iterable[tuple[str, str | None]]) -> Mapping[str, str | None]:
    """The values of ``raw_pairs``, interpolated as ``dotenv_values`` does, over the settings env.

    A ``${NAME}`` reads the pairs before it, then the env; python-dotenv's own interpolation
    reads ``os.environ`` alone.
    """
    values: dict[str, str | None] = {}
    known = ChainMap(values, cast(MutableMapping[str, str | None], settings_env()))
    for name, value in raw_pairs:
        values[name] = None if value is None else "".join(atom.resolve(known) for atom in parse_variables(value))
    return MappingProxyType(values)


def _referenced_names(raw_pairs: tuple[tuple[str, str | None], ...]) -> tuple[str, ...]:
    names = {
        atom.name
        for _, value in raw_pairs
        if value is not None
        for atom in parse_variables(value)
        if isinstance(atom, Variable)
    }
    return tuple(sorted(names))


def _parse(path: Path, encoding: str) -> _EnvFileEntry:
    with open(path, encoding=encoding) as fh:
        identity = _identity_of(os.fstat(fh.fileno()))
        raw_pairs = tuple(DotEnv(dotenv_path=None, stream=fh, interpolate=False).parse())
    referenced = _referenced_names(raw_pairs)
    snapshot = _snapshot(referenced)
    return _EnvFileEntry(
        identity=identity,
        encoding=encoding,
        raw_pairs=raw_pairs,
        referenced=referenced,
        env_snapshot=snapshot,
        values=_resolve(raw_pairs),
    )


def read_env_file(path: Path, *, encoding: str | None) -> Mapping[str, str | None]:
    """The values of the env file at ``path``, as ``dotenv_values`` returns them under the settings env.

    Served from the cache while the file's identity, the encoding, and the values
    of the variables the file interpolates are unchanged. A failed read or parse
    stores nothing and raises.
    """
    resolved_encoding = encoding or _DEFAULT_ENCODING
    try:
        st = os.stat(path)
    except OSError:
        # ``dotenv_values`` reads an unreachable path as an empty file.
        return {}
    if not stat.S_ISREG(st.st_mode):
        return _resolve(DotEnv(path, encoding=resolved_encoding, interpolate=False).parse())

    key = os.path.abspath(path)
    entry = _ENV_FILE_CACHE.get(key)
    if entry is not None and entry.identity == _identity_of(st) and entry.encoding == resolved_encoding:
        snapshot = _snapshot(entry.referenced)
        if snapshot == entry.env_snapshot:
            return entry.values
        entry = _EnvFileEntry(
            identity=entry.identity,
            encoding=entry.encoding,
            raw_pairs=entry.raw_pairs,
            referenced=entry.referenced,
            env_snapshot=snapshot,
            values=_resolve(entry.raw_pairs),
        )
    else:
        entry = _parse(path, resolved_encoding)
    _ENV_FILE_CACHE[key] = entry
    return entry.values


class TaiDotEnvSettingsSource(DotEnvSettingsSource):
    """The framework's dotenv source, reading each env file through :func:`read_env_file`.

    The multi-file order, the FIFO handling and ``dotenv_filtering`` are the
    framework's own; only the per-file read is served from the cache.
    """

    @override
    def _read_env_file(self, file_path: Path) -> Mapping[str, str | None]:
        return parse_env_vars(
            read_env_file(file_path, encoding=self.env_file_encoding),
            self.case_sensitive,
            self.env_ignore_empty,
            self.env_parse_none_str,
        )
