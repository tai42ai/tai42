"""Fixtures the whole suite shares: isolation from the developer machine's ambient settings env, a private
fork gate, the root logger restored after a test that sets logging up, and a bound backend liveness file.

``TaiBaseSettings`` reads both process env vars and a ``.env`` in the current
working directory, and ``.env.example`` invites developers to create one with
``LLM_MODEL=`` / ``REDIS_URL=`` / ``PG_HOST=`` etc. Any such export or a populated
repo-root ``.env`` would flip the default-asserting settings tests (in
``tests/settings`` and ``tests/llm``, which assert the built-in defaults). The
autouse ``_isolate_settings_env`` gives every test a clean slate regardless of the host.
"""

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_kit.fork_gate import ForkGate
from tai42_kit.liveness.testing import liveness_file_at
from tai42_kit.unix_socket_testing import unix_socket_dir_at
from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_library_provider import pinned

# Env-var prefixes every kit settings group reads. ``LLM_`` also covers
# ``LLM_PROVIDER_``; ``CONTEXT_`` covers ``CONTEXT_OVERFLOW_`` and
# ``CONTEXT_EDITING_``; ``SUMMARIZATION_`` covers ``SUMMARIZATION_MIDDLEWARE_``;
# ``PG_`` / ``REDIS_`` cover the connection-settings field names;
# ``MCP_CLIENT_`` covers the MCP connect/call timeouts; ``JQ_`` covers the jq
# evaluation budget; ``TAI_URL_GUARD_`` covers the SSRF guard policy. Keep in
# step with the ``env_prefix`` of every settings class under ``src/tai42_kit``.
_SETTINGS_ENV_PREFIXES = (
    "MODEL_REPLAY_",
    "LLM_",
    "EMBEDDING_",
    "TRIMMING_MIDDLEWARE_",
    "CONTEXT_",
    "SUMMARIZATION_",
    "PG_",
    "REDIS_",
    "MCP_CLIENT_",
    "JQ_",
    "TAI_URL_GUARD_",
    "TAI_BACKEND_LIVENESS_",
    "TAI_SANDBOX_",
    "COMPUTE_",
    # The shared connection namespace the Postgres/Redis settings fall back to;
    # an ambient ``TAI_DEFAULT_*`` would resolve a connection the default-asserting
    # tests expect to be unconfigured.
    "TAI_DEFAULT_",
)

# Exact env-var names that share no prefix with the groups above: the logging
# global, plus the five unprefixed fields of the registry-excluded
# connection-settings bases (``RedisConnectionSettings.decode_responses`` /
# ``socket_timeout`` / ``socket_connect_timeout`` / ``retry_on_timeout`` /
# ``retry_attempts``), which no prefix above would match.
_SETTINGS_ENV_NAMES = (
    "TAI_LOG_LEVEL",
    "DECODE_RESPONSES",
    "SOCKET_TIMEOUT",
    "SOCKET_CONNECT_TIMEOUT",
    "RETRY_ON_TIMEOUT",
    "RETRY_ATTEMPTS",
    # The unprefixed fields of ``BackendDispatchSettings``. ``MANIFEST_KEY`` is
    # also the DEFAULT VALUE of ``manifest_key``, so a backend process that
    # exported its resolved manifest under that name has an env var whose value
    # is a whole manifest waiting to be read back as a key name.
    "MANIFEST_KEY",
    "TASK_TIMEOUT",
    "TOOL_NAME_ARG",
)


@pytest.fixture
def empty_jq_library() -> Iterator[None]:
    """The empty jq library bound around the test, for jq programs that call no library function."""
    with pinned(NO_LIBRARY):
        yield


@pytest.fixture
def gate() -> Iterator[ForkGate]:
    """A private gate per test — the module singleton is process-wide state.

    A guard a test installs stays registered with the interpreter's fork hooks (they
    cannot be undone), so the fixture drops it: the hooks of an unguarded gate do nothing.
    """
    private = ForkGate()
    with private.without_fork_guard():
        yield private


@pytest.fixture
def root_logger_restored() -> Iterator[logging.Logger]:
    """Snapshot the root logger; setup_logging (force=True) replaces its handlers."""
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    try:
        yield root
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)


@pytest.fixture
def liveness_path(tmp_path: Path) -> Iterator[Path]:
    """The backend liveness file bound for the test, inside the test's own directory."""
    with liveness_file_at(tmp_path / "liveness") as path:
        yield path


@pytest.fixture
def uds_dir(tmp_path: Path) -> Iterator[Path]:
    """The test's ``tmp_path`` as a CWD-relative directory to bind unix sockets in."""
    with unix_socket_dir_at(tmp_path) as directory:
        yield directory


@pytest.fixture(autouse=True)
def _reset_client_epoch() -> object:
    """Restore the process-wide client epoch after any test that advances it.

    ``advance_client_epoch`` mutates one module-level counter shared by the pool
    maps, the registries, and the settings-cache stamp; without a restore, a test
    that advances it would leak a non-zero epoch into every later test.
    """
    from tai42_kit.clients import base as client_base

    saved = client_base._client_epoch
    yield
    client_base._client_epoch = saved


@pytest.fixture(autouse=True)
def _reset_settings() -> object:
    """Drop every cached settings accessor before and after each test.

    Cached accessors serve what they resolved first; a test that sets env reads it
    only after a reset, so each test starts and ends with nothing cached.
    """
    from tai42_kit.settings import reset_all_settings

    reset_all_settings()
    yield
    reset_all_settings()


@pytest.fixture(autouse=True)
def _isolate_settings_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear ambient kit settings env and run each test from a scratch CWD.

    Removes every env var a kit settings class reads, then ``chdir``s into an
    empty ``tmp_path`` so a ``.env`` in the repo root cannot leak in (settings
    read ``.env`` relative to the CWD). A test that needs a value sets it itself
    after this fixture has cleared the slate.
    """
    for name in list(os.environ):
        if name.startswith(_SETTINGS_ENV_PREFIXES) or name in _SETTINGS_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
