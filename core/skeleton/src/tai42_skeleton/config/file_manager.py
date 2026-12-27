"""File-based configuration manager.

Implements :class:`~tai42_contract.config.manager.ConfigManager` for the ``file``
config mode.  Reads and writes ``.env`` files and ``manifest.yml`` on the
local filesystem.
"""

import copy
import fcntl
import io
import logging
import os
import re
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, cast

from dotenv import dotenv_values
from dotenv.parser import parse_stream
from ruamel.yaml.comments import CommentedMap
from tai42_contract.config.manager import FILE_STORED_ENV_NAME, ConfigManager, file_config_dir
from tai42_kit.utils.data import (
    ManifestParseCache,
    load_manifest,
    merge_and_dump_manifest,
    parse_manifest_expanded,
)

from tai42_skeleton.settings.settings import CoreSettings

logger = logging.getLogger(__name__)


def _acquire_exclusive_lock(fd: int) -> None:
    """Take a blocking exclusive ``flock`` on the file *fd* refers to."""
    fcntl.flock(fd, fcntl.LOCK_EX)


def _acquire_exclusive_record_lock(fd: int) -> None:
    """Take a blocking exclusive POSIX record lock (``F_SETLKW``) on the whole file *fd* refers to.

    The kernel releases a record lock when the holding process terminates, and a child
    created by ``fork`` does not inherit it.
    """
    fcntl.lockf(fd, fcntl.LOCK_EX)


class _ProcessSpanLocks:
    """One ``threading.Lock`` per write-span lock file, shared by every manager in this process.

    A POSIX record lock belongs to the process, not to the descriptor: a second ``lockf`` from
    the same process is granted at once, and closing ANY descriptor of the file drops the
    process's lock. Two spans of one process on one file would therefore both be granted, and
    the first to close would leave the other holding nothing against other processes. A span
    holds its path's lock here from before it opens the lock file until after it closes it, so
    at most one span of this process has the file open at a time, whichever thread runs it.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def for_path(self, path: str) -> threading.Lock:
        """The lock of the resolved *path*, created on first use."""
        key = os.path.realpath(path)
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = threading.Lock()
            return lock

    def reset_after_fork(self) -> None:
        """Start a forked child with no lock held: it inherits no record lock and none of the parent's threads."""
        self._guard = threading.Lock()
        self._locks = {}


_span_locks = _ProcessSpanLocks()
os.register_at_fork(after_in_child=_span_locks.reset_after_fork)


# An env key is a shell-identifier: a letter/underscore then letters/digits/
# underscores. Anything else (a newline, ``=``, a space) could inject a second
# assignment or corrupt the parse, so it is rejected loudly.
ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Every config-store file is read and written in this encoding, never the locale's.
_STORE_ENCODING = "utf-8"


def _dotenv_serialize_value(value: str) -> str:
    """Serialize *value* as a double-quoted ``.env`` literal that ``dotenv_values`` parses back to the exact string.

    The write side of :meth:`read_env`. Backslash is escaped first (so real backslashes survive), then the double
    quote and newline/carriage-return that would otherwise break out of the quote
    or split the line. Every other character rides through the quotes verbatim.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def _read_text_if_present(path: str, *, newline: str | None = None) -> str | None:
    """The text of the file at ``path``, or ``None`` where there is none; a file there that cannot be read raises.

    ``newline`` is :func:`open`'s: ``""`` keeps the file's own line ends.
    """
    try:
        with open(path, encoding=_STORE_ENCODING, newline=newline) as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _parse_env_text(text: str) -> dict[str, str]:
    """The ``{key: value}`` map of ``.env`` text; a key with a blank value or none is not set, so it is dropped."""
    # Every line end is read as ``\n``, inside a quoted value too.
    parsed = dotenv_values(stream=io.StringIO(text, newline=None), interpolate=False)
    return {k: v for k, v in parsed.items() if v}


def _refuse_invalid_env_keys(config: dict[str, str]) -> None:
    """Raise :class:`ValueError` on the first key of *config* that is not a shell identifier."""
    for key in config:
        if not ENV_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid env key {key!r}: must match [A-Za-z_][A-Za-z0-9_]*")


def _env_line(key: str, value: str, line_end: str = "\n") -> str:
    return f"{key}={_dotenv_serialize_value(value)}{line_end}"


def _swallowing_line(stored: str, written: str) -> int | None:
    """The number of the line of *stored* whose open quote closes in *written*, so that it takes in the lines between.

    The parser skips a line it cannot read; the first one skipped in *stored* and not in *written* is that line.
    """
    skipped = Counter(b.original.string.strip() for b in parse_stream(io.StringIO(written)) if b.error)
    end = 0
    for binding in parse_stream(io.StringIO(stored)):
        source = binding.original.string
        end += len(source)
        if not binding.error:
            continue
        if skipped[source.strip()]:
            skipped[source.strip()] -= 1
            continue
        # The parser's own line number is the first of the blank lines before the text.
        return stored.count("\n", 0, end - len(source.lstrip())) + 1
    return None


def _refuse_env_text_not_holding(content: str, expected: dict[str, str], *, stored: str = "") -> None:
    """Raise :class:`ValueError` naming each key of *expected* that the ``.env`` text *content* does not parse back to.

    The text is re-parsed by :func:`_parse_env_text` with a trailing sentinel binding appended, so a value serialized
    last is also proven in a non-final position. A value that does not parse back would drop that key and every key
    after it on the next read. Where an open quote of the *stored* text the content is made from is the cause, the
    refusal names that line instead. The sentinel key is grown with ``_`` until no expected key is named so, since the
    parse is last-wins.
    """
    probe_key = "_TAI_ENV_ROUNDTRIP_PROBE"
    while probe_key in expected:
        probe_key += "_"
    ended = content if content.endswith("\n") or not content else f"{content}\n"
    probed = f'{ended}{probe_key}="0"\n'
    reparsed = _parse_env_text(probed)
    corrupted = [key for key, value in expected.items() if reparsed.get(key) != value]
    if corrupted:
        line = _swallowing_line(stored, probed)
        if line is not None:
            raise ValueError(
                f"line {line} of the stored .env opens a quote it never closes, which would take in the lines after "
                "it: close the quote or remove the line, then save again"
            )
        names = ", ".join(repr(key) for key in corrupted)
        raise ValueError(f"env value for {names} cannot be round-tripped through the .env format")


def _serialize_env(config: dict[str, str]) -> str:
    """The ``.env`` text of *config*, empty and ``None`` values dropped, proven to parse back to every written value."""
    written = {k: v for k, v in config.items() if v}
    content = "".join(_env_line(key, value) for key, value in written.items())
    _refuse_env_text_not_holding(content, written)
    return content


def _merge_env_text(text: str, config: dict[str, str]) -> str:
    """The ``.env`` *text* with *config* written into it, proven to parse back to every value the result holds.

    Only the lines of a key whose value *config* changes are touched: the first is replaced in place and the
    others dropped, all are dropped for an empty or ``None`` value, and a key the text does not hold is added at
    the end. Every other line, comments and blank lines included, stays as it is, and a written line ends as the
    text's own lines do.
    """
    line_end = "\r\n" if "\r\n" in text else "\n"
    stored = _parse_env_text(text)
    changed = {key: value or "" for key, value in config.items() if (value or "") != stored.get(key, "")}
    pending = {key: value for key, value in changed.items() if value}
    parts: list[str] = []
    for binding in parse_stream(io.StringIO(text)):
        source = binding.original.string
        if binding.key not in changed:
            parts.append(source)
            continue
        # The parser counts the blank lines before a key as part of its binding.
        blank = source[: len(source) - len(source.lstrip())]
        parts.append(blank[: blank.rfind("\n") + 1])
        if binding.key in pending:
            parts.append(_env_line(binding.key, pending.pop(binding.key), line_end))
    content = "".join(parts)
    if pending and content and not content.endswith("\n"):
        content += line_end
    content += "".join(_env_line(key, value, line_end) for key, value in pending.items())
    expected = {key: value for key, value in {**stored, **changed}.items() if value}
    _refuse_env_text_not_holding(content, expected, stored=text)
    return content


class FileConfigManager(ConfigManager):
    """Config backend that reads/writes local ``.env`` and manifest files.

    ``config_dir_path`` resolves to the constructor arg, then
    ``TAI_CONFIG_DIR_PATH``, then ``"/app"``; every anchored path (env, manifest,
    defaults) is rooted there. ``TAI_MANIFEST_PATH`` overrides the manifest
    path.
    """

    def __init__(self, config_dir_path: str | None = None) -> None:
        """Anchor the manager at ``config_dir_path``, else ``TAI_CONFIG_DIR_PATH``, else ``/app``."""
        # ``TAI_CONFIG_DIR_PATH`` is a bootstrap path read here directly; it is
        # classified excluded on ``ConfigModeSettings.config_dir_path`` so the
        # reload boundary refuses any profile that tries to carry it.
        self._config_dir_path = config_dir_path or file_config_dir(os.environ)
        # The preserved read's parse of the manifest text. The write transactions parse their own
        # private document, so a raising mutator never reaches what a read serves.
        self._preserved_parse = ManifestParseCache()

    @property
    def env_path(self) -> str:
        """The stored env file this manager reads and writes: ``.env`` in the config dir."""
        return os.path.join(self._config_dir_path, FILE_STORED_ENV_NAME)

    @property
    def manifest_path(self) -> str:
        """The manifest file this manager reads and writes: ``TAI_MANIFEST_PATH``, else ``manifest.yml`` in the dir.

        A fresh settings read per call: launchers set the variable after import.
        """
        return CoreSettings().manifest_path or os.path.join(self._config_dir_path, "manifest.yml")

    @property
    def _defaults_manifest_path(self) -> str:
        return os.path.join(self._config_dir_path, "templates", "manifest.yml")

    @contextmanager
    def _file_lock(self, path: str) -> Iterator[None]:
        """Serialize a read-modify-write on *path* across processes.

        Takes a blocking exclusive POSIX ``flock`` on a SIDECAR lock file
        (``<path>.lock``, created ``0600``) held for the whole read → modify →
        atomic-write span the caller wraps, so a concurrent worker's RMW cannot
        interleave and lose an update. The lock subject is the sidecar, never
        *path* itself: the atomic write replaces *path* with ``os.replace``, which
        swaps the target's inode out from under any lock held on it, making a lock
        on the target useless.

        This is the per-file lock primitive; :meth:`_manifest_transaction` builds the
        manifest read-modify-write span on top of it, and :meth:`write_env` uses it
        for the env file. The store-wide write span is :meth:`exclusive_write`, on a
        file of its own: closing any descriptor of a file releases every record lock the
        process holds on it, so the span's file is one no per-file lock ever opens.

        An ``OSError`` from opening the lock file or acquiring the lock propagates
        loudly; there is no timeout or retry loop (the critical section is a
        sub-millisecond atomic write).
        """
        fd = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _acquire_exclusive_lock(fd)
            yield
        finally:
            # Closing the descriptor releases the flock.
            os.close(fd)

    @contextmanager
    def _manifest_transaction(self) -> Iterator[None]:
        """Hold the manifest sidecar lock across a whole read → mutate → write span.

        :meth:`mutate_manifest` and :meth:`replace_manifest` run their ENTIRE
        read-modify-write under this one lock, so a concurrent worker cannot
        interleave between another writer's read and write and lose an update.
        """
        with self._file_lock(self.manifest_path):
            yield

    @contextmanager
    def exclusive_write(self) -> Iterator[None]:
        """Hold the store-wide write span: a record lock on ``<config_dir>/.config-write.lock``.

        Blocks until no other span holds the file, in this process or another. A POSIX record
        lock (``F_SETLKW``) rather than a ``flock``: the kernel releases it when the holder
        terminates, and a child a worker forks while it holds the span does not inherit it, so
        the release on exit is the only release. A record lock does not exclude the process
        that holds it, so the span first takes this process's lock for the file
        (:class:`_ProcessSpanLocks`) and keeps it until the descriptor is closed: the span
        admits one thread of this process at a time, from before the lock file is opened until
        after its descriptor is closed, whichever thread enters and whichever exits. There is
        no timeout or retry loop: the holder's own steps carry their budgets, and the caller
        records the wait on the waiting request. An ``OSError`` from opening the lock file or
        taking the lock propagates loudly.
        """
        path = os.path.join(self._config_dir_path, ".config-write.lock")
        with _span_locks.for_path(path):
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                _acquire_exclusive_record_lock(fd)
                yield
            finally:
                # Closing the descriptor releases the record lock; a close(2) error is raised from the
                # exit after the descriptor — and with it the lock — is gone, and the process-local
                # lock is released by the enclosing ``with``.
                os.close(fd)

    # -- Environment configuration -------------------------------------------

    def read_env(self) -> dict[str, str]:
        """Parse the ``.env`` file into a ``{key: value}`` dict.

        The file's text is parsed by :func:`dotenv.dotenv_values`, which handles ``export``,
        inline comments, quoting, and escapes. Interpolation is disabled, so
        values are returned literally — a ``$`` or ``${VAR}`` in a value is not
        POSIX-expanded, making the double-quoted serializer a true inverse.
        """
        text = self._read_env_text_if_present()
        if text is None:
            raise FileNotFoundError(f"Env file not found: {self.env_path}")
        return _parse_env_text(text)

    def _read_env_text_if_present(self) -> str | None:
        path = self.env_path
        try:
            return _read_text_if_present(path, newline="")
        except OSError:
            logger.error("Failed to read env file: %s", path, exc_info=True)
            raise

    def write_env(self, config: dict[str, str]) -> None:
        """Merge *config* into the ``.env`` file.

        Every incoming key is validated against a shell-identifier charset
        (raising :class:`ValueError` otherwise), and every value is serialized as
        a double-quoted literal so a write followed by :meth:`read_env` is an exact
        round-trip — a newline, ``#``, quote, or leading/trailing space survives
        instead of injecting a key or being silently truncated. Only the lines of the keys
        whose value *config* changes are touched, so comments, blank lines and every other
        line stay as they are; a key given an empty / ``None`` value is removed.

        Before the file is written, the merged content is re-parsed with the
        same parser as :meth:`read_env` and every value is compared to its parsed result; a
        value the parser cannot round-trip (which would silently drop that key and
        every key after it on the next reload) raises :class:`ValueError` naming the
        offending key, or the stored line whose open quote is the cause, and no write happens.
        """
        _refuse_invalid_env_keys(config)
        path = self.env_path
        # The whole read-modify-write (re-read existing → merge → atomic write) runs
        # under the env sidecar lock so a concurrent worker's write cannot merge
        # against a stale base and drop this write's keys.
        with self._file_lock(path):
            content = _merge_env_text(self._read_env_text_if_present() or "", config)
            try:
                self._atomic_write(path, content)
            except OSError:
                logger.error("Failed to write env file: %s", path, exc_info=True)
                raise

    def replace_env(self, config: dict[str, str]) -> None:
        """Replace the whole ``.env`` file with *config* (whole-map, NOT a merge).

        Same charset validation, round-trip probe, value format, sidecar lock, and atomic
        write as :meth:`write_env`, except *config* becomes the ENTIRE file: a key absent
        from *config* is DELETED and no line of the old file survives. Empty / ``None``
        values are dropped.
        """
        _refuse_invalid_env_keys(config)
        path = self.env_path
        # The whole write runs under the env sidecar lock so a concurrent worker's
        # write cannot interleave with this replace; unlike write_env there is no
        # read-of-existing to serialize against, but the atomic write still must not
        # race another writer's replace.
        with self._file_lock(path):
            content = _serialize_env(config)
            try:
                self._atomic_write(path, content)
            except OSError:
                logger.error("Failed to write env file: %s", path, exc_info=True)
                raise

    # -- Manifest configuration ----------------------------------------------

    # Two YAML views of the manifest: the runtime expands ``!ENV`` tags to their
    # env values; the write-merge preserves them as tags so the operator-authored
    # placeholder survives a round-trip (instead of baking the secret to disk).

    def _load_yaml_preserved(self, path: str) -> CommentedMap:
        """Load ``path`` with ``!ENV`` tags preserved as ``"!ENV <expr>"`` marker strings (round-trip view).

        Comments, key ordering, and formatting are kept for a later dump. Where there is no file at ``path``
        the document is empty.
        """
        text = _read_text_if_present(path)
        return CommentedMap() if text is None else load_manifest(text)

    def _read_manifest_text(self) -> str:
        path = self.manifest_path
        text = _read_text_if_present(path)
        if text is None:
            raise FileNotFoundError(f"Manifest not found: {path}")
        return text

    def read_manifest(self) -> dict:
        """Read ``manifest.yml`` with ``!ENV`` tags EXPANDED (runtime view).

        This is the worker BOOT / runtime read, so it TOLERATES a marker whose var is
        not yet resolved — the fleet backup/import/convergence pattern seeds a manifest
        whose env is supplied AFTER boot, and an unresolved required marker transiently
        materializes to ``pyaml_env``'s literal ``"N/A"`` until the env write lands.
        Refusing it here would abort boot for a legitimate deferred-env deployment. A
        mutation that INTRODUCES a dangling marker is still refused at the write/replace
        validation (:class:`~tai42_skeleton.config.service.ConfigService`) and by the
        offline CLI ``validate`` — closing the silent WRITE path, never the boot read.
        """
        return parse_manifest_expanded(self._read_manifest_text())

    def read_manifest_preserved(self) -> dict:
        """Read ``manifest.yml`` with ``!ENV`` tags PRESERVED as ``"!ENV <expr>"`` marker strings (round-trip view).

        No secret values are resolved. The file is read on every call and its text parsed once per
        distinct content, so a write by any process or a hand edit is served on the next read. The
        document is shared with every later read of the same content and is read-only: an edit goes
        through :meth:`mutate_manifest`, or onto a copy the caller makes.
        """
        return self._preserved_parse.load(self._read_manifest_text())

    def read_defaults_manifest(self) -> dict:
        """Read template defaults with ``!ENV`` tags EXPANDED (runtime view).

        A missing defaults file is optional and yields ``{}``; an unreadable or malformed
        one raises so the broken template surfaces instead of silently dropping the
        defaults from the write-merge backfill. Like :meth:`read_manifest` this is a
        boot/runtime read, so it TOLERATES a not-yet-resolved marker (the deferred-env
        pattern); a dangling marker is refused only at the write/replace validation and
        the offline CLI ``validate``, never here.
        """
        text = _read_text_if_present(self._defaults_manifest_path)
        return {} if text is None else parse_manifest_expanded(text)

    def mutate_manifest(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Atomically read-modify-write the manifest under the transaction lock.

        Inside the shared manifest transaction: the current manifest is read in the
        PRESERVED view (every ``!ENV <expr>`` kept as its literal marker string, so
        no secret is resolved), ``mutator`` edits that round-trip document IN PLACE,
        and the edited document is dumped (defaults backfilling only keys it is
        missing) and written atomically. Untouched keys keep their values, comments,
        and ordering; no other writer's change can interleave between the read and
        the write. Returns the persisted preserved-view document.

        Because the mutator only ever sees marker strings, a resolved secret can
        never be present to bake to disk — the ``!ENV`` preservation is structural
        here, not a post-hoc scan. A ``mutator`` exception aborts the transaction
        with nothing written and propagates unchanged. Validation of the mutated
        document against the resolved view is the caller's concern.
        """
        with self._manifest_transaction():
            document = self._load_yaml_preserved(self.manifest_path)
            # A mutator exception propagates here, before any write — nothing lands.
            mutator(document)
            content = merge_and_dump_manifest(self._load_yaml_preserved(self._defaults_manifest_path), document, {})
            path = self.manifest_path
            try:
                self._atomic_write(path, content)
            except OSError:
                logger.error("Failed to write manifest file: %s", path, exc_info=True)
                raise
        return document

    def replace_manifest(self, document: dict[str, Any]) -> dict[str, Any]:
        """Atomically replace the whole persisted manifest under the transaction lock.

        Inside the shared manifest transaction: *document* becomes the entire stored
        manifest — a key absent from *document* is DELETED, nothing from the old
        manifest survives uninvited (defaults still backfill keys *document* is
        missing). The document is dumped verbatim and written atomically; it is not
        read or re-preserved, so building it from the preserved view (``!ENV`` marker
        strings, never resolved secrets) is the caller's obligation. Returns the
        persisted document (a copy of *document* with defaults backfilled); the
        caller's dict is left untouched.
        """
        with self._manifest_transaction():
            persisted = cast("CommentedMap", copy.deepcopy(document))
            content = merge_and_dump_manifest(self._load_yaml_preserved(self._defaults_manifest_path), persisted, {})
            path = self.manifest_path
            try:
                self._atomic_write(path, content)
            except OSError:
                logger.error("Failed to write manifest file: %s", path, exc_info=True)
                raise
        return persisted

    @staticmethod
    def _atomic_write(path: str, content: str) -> None:
        """Write *content* to *path* atomically with ``0600`` permissions.

        A uniquely-named temp file is created ``0600`` in the target's own
        directory (so ``os.replace`` stays on one filesystem), flushed + fsynced,
        then renamed over the target — atomic on POSIX, so a crash mid-write never
        leaves a truncated secret store. The unique name avoids colliding with a
        temp left by a previously crashed write. Failures propagate loudly after
        the orphan temp is removed. After the rename, the target directory is
        fsynced so the rename itself is durable across a crash.
        """
        directory = os.path.dirname(path) or "."
        fd, tmp = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w", encoding=_STORE_ENCODING) as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                logger.error("Failed to remove temp file after a failed write: %s", tmp, exc_info=True)
            raise
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def build_config_manager() -> ConfigManager:
    """Provider entry point for the ``file`` config mode (the factory convention)."""
    return FileConfigManager()
