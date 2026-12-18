"""Shared invocation context for the ``tai`` CLI.

The root callback builds an :class:`AppContext` and stashes it on the Typer
context; every remote command reads it to obtain a configured
:class:`~tai42_cli.client.ApiClient`. Resolution of the server URL and the
API key is lazy — a local command such as ``tai serve`` never triggers the
interactive key prompt.

Server URL resolution order: ``--server`` flag → ``TAI_SERVER_URL`` env →
``config.toml`` → the local default built from :data:`DEFAULT_LOCAL_PORT`.

API key resolution order: ``--api-key-stdin`` (read one line from stdin) →
``TAI_API_KEY`` env → ``config.toml`` → an interactive prompt as a last resort.
There is deliberately no ``--api-key VALUE`` flag: a value on the command line
leaks through ``ps``/``/proc`` and shell history.

Read-timeout resolution order: ``--timeout`` flag → ``TAI_CLI_TIMEOUT_SECONDS``
env → the client's default. The override tunes only the read window; the connect
window stays snappy so a dead server still fails fast.

A session attach's reconnecting resolves the same way: ``--reconnect-interval`` flag →
``TAI_CLI_RECONNECT_INTERVAL_SECONDS`` env → :data:`DEFAULT_RECONNECT_INTERVAL_SECONDS`, and
``--reconnect-attempts`` flag → ``TAI_CLI_RECONNECT_ATTEMPTS`` env → :data:`DEFAULT_RECONNECT_ATTEMPTS`.
"""

import math
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

import typer
from tai42_contract.app import DEFAULT_LOCAL_PORT

from tai42_cli.client import DEFAULT_READ_TIMEOUT_SECONDS, ApiClient

SERVER_URL_ENV = "TAI_SERVER_URL"
API_KEY_ENV = "TAI_API_KEY"
TIMEOUT_ENV = "TAI_CLI_TIMEOUT_SECONDS"
RECONNECT_INTERVAL_ENV = "TAI_CLI_RECONNECT_INTERVAL_SECONDS"
RECONNECT_ATTEMPTS_ENV = "TAI_CLI_RECONNECT_ATTEMPTS"

DEFAULT_RECONNECT_INTERVAL_SECONDS = 1.0
DEFAULT_RECONNECT_ATTEMPTS = 10


def config_path() -> Path:
    """Resolve the CLI config file location.

    ``$XDG_CONFIG_HOME/tai/config.toml`` when ``XDG_CONFIG_HOME`` is set, else ``~/.config/tai/config.toml``.
    """
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "tai" / "config.toml"


def load_config() -> dict[str, Any]:
    """Parse the CLI config file, or return an empty mapping when it is absent.

    A malformed config file raises loudly rather than being silently ignored.
    """
    path = config_path()
    if not path.exists():
        return {}
    with path.open("rb") as handle:
        try:
            return tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise typer.BadParameter(f"malformed config file {path}: {exc}", param_hint="config.toml") from exc


def default_server_url() -> str:
    """The local server URL built from :data:`DEFAULT_LOCAL_PORT`."""
    return f"http://127.0.0.1:{DEFAULT_LOCAL_PORT}"


def resolve_server_url(override: str | None) -> str:
    """Resolve the server URL: ``override`` → ``TAI_SERVER_URL`` env → config file → the local default."""
    if override:
        return override
    from_env = os.environ.get(SERVER_URL_ENV)
    if from_env:
        return from_env
    from_config = load_config().get("server_url")
    if isinstance(from_config, str) and from_config:
        return from_config
    return default_server_url()


def resolve_api_key(*, from_stdin: bool) -> str:
    """Resolve the API key: stdin (when ``from_stdin``) → ``TAI_API_KEY`` env → config file → an interactive prompt."""
    if from_stdin:
        key = sys.stdin.readline().strip()
        if not key:
            raise typer.BadParameter("no API key was provided on stdin.", param_hint="--api-key-stdin")
        return key
    from_env = os.environ.get(API_KEY_ENV)
    if from_env:
        return from_env
    from_config = load_config().get("api_key")
    if isinstance(from_config, str) and from_config:
        return from_config
    return typer.prompt("API key", hide_input=True)


def _positive_seconds(value: float, *, name: str, source: str) -> float:
    if not math.isfinite(value) or value <= 0:
        raise typer.BadParameter(f"{name} must be a positive finite number of seconds, got {value}", param_hint=source)
    return value


def _resolve_seconds(override: float | None, *, name: str, flag: str, env: str, default: float) -> float:
    """A window in seconds: ``override`` → the ``env`` variable → ``default``; one not positive and finite raises."""
    if override is not None:
        return _positive_seconds(override, name=name, source=flag)
    from_env = os.environ.get(env)
    if from_env:
        try:
            value = float(from_env)
        except ValueError as exc:
            raise typer.BadParameter(f"{from_env!r} is not a number", param_hint=env) from exc
        return _positive_seconds(value, name=name, source=env)
    return default


def resolve_timeout(override: float | None) -> float:
    """The read-timeout window for the HTTP client, in seconds.

    Resolution order: the ``--timeout`` flag → the ``TAI_CLI_TIMEOUT_SECONDS``
    env var → the client's default. Only the read window is tuned; connect stays
    snappy. A non-numeric, non-positive, or non-finite value raises loudly.
    """
    return _resolve_seconds(
        override, name="timeout", flag="--timeout", env=TIMEOUT_ENV, default=DEFAULT_READ_TIMEOUT_SECONDS
    )


def resolve_reconnect_interval(override: float | None) -> float:
    """The seconds between two reconnects of a session attach, refused as :func:`resolve_timeout` refuses."""
    return _resolve_seconds(
        override,
        name="reconnect interval",
        flag="--reconnect-interval",
        env=RECONNECT_INTERVAL_ENV,
        default=DEFAULT_RECONNECT_INTERVAL_SECONDS,
    )


def _positive_count(value: int, *, source: str) -> int:
    if value <= 0:
        raise typer.BadParameter(f"reconnect attempts must be a positive whole number, got {value}", param_hint=source)
    return value


def resolve_reconnect_attempts(override: int | None) -> int:
    """How many times in a row a session attach reconnects; a non-whole or non-positive number raises loudly."""
    if override is not None:
        return _positive_count(override, source="--reconnect-attempts")
    from_env = os.environ.get(RECONNECT_ATTEMPTS_ENV)
    if from_env:
        try:
            value = int(from_env)
        except ValueError as exc:
            raise typer.BadParameter(f"{from_env!r} is not a whole number", param_hint=RECONNECT_ATTEMPTS_ENV) from exc
        return _positive_count(value, source=RECONNECT_ATTEMPTS_ENV)
    return DEFAULT_RECONNECT_ATTEMPTS


class AppContext:
    """Per-invocation CLI state for the ``tai`` commands.

    Holds the global flags plus lazy access to the resolved server URL, API key, and a configured
    :class:`ApiClient`.
    """

    def __init__(
        self,
        *,
        json_output: bool,
        server_override: str | None,
        api_key_stdin: bool,
        timeout_override: float | None,
    ) -> None:
        """Store the global flags; the server URL, API key, and timeout resolve lazily on first access."""
        self.json_output = json_output
        self._server_override = server_override
        self._api_key_stdin = api_key_stdin
        self._timeout_override = timeout_override
        self._server_url: str | None = None
        self._api_key: str | None = None
        self._read_timeout: float | None = None

    @property
    def server_url(self) -> str:
        """The resolved server URL, computed once on first access."""
        if self._server_url is None:
            self._server_url = resolve_server_url(self._server_override)
        return self._server_url

    @property
    def api_key(self) -> str:
        """The resolved API key, computed once on first access."""
        if self._api_key is None:
            self._api_key = resolve_api_key(from_stdin=self._api_key_stdin)
        return self._api_key

    @property
    def read_timeout(self) -> float:
        """The resolved read-timeout window in seconds, computed once on first access."""
        if self._read_timeout is None:
            self._read_timeout = resolve_timeout(self._timeout_override)
        return self._read_timeout

    def client(self, *, anonymous: bool = False) -> ApiClient:
        """A configured client for the resolved server + API key.

        With ``anonymous=True`` the client carries NO credential — the api-key
        resolution (and its interactive prompt) is never triggered — for the public
        doors ``tai auth claim`` calls (it has no key yet).
        """
        return ApiClient(
            self.server_url,
            None if anonymous else self.api_key,
            read_timeout=self.read_timeout,
        )
