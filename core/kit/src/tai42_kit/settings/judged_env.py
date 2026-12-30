"""The env a settings construction reads: the process's, or the one judged in the current context."""

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import cast

from pydantic_settings import EnvSettingsSource, PydanticBaseSettingsSource
from pydantic_settings.sources.utils import parse_env_vars

__all__ = ["judged_settings_env", "reading_settings_env", "settings_env"]

# The env judged in the current context; ``None`` where settings read the process's own.
_JUDGED_ENV: ContextVar[Mapping[str, str] | None] = ContextVar("tai42_judged_settings_env", default=None)


@contextmanager
def judged_settings_env(env: Mapping[str, str]) -> Iterator[None]:
    """Read ``env`` as the whole env in every settings construction inside the block; ``os.environ`` is untouched.

    Blocks nest, the innermost env the one read. The state is held in a context variable: a task
    created inside the block copies the context and so reads ``env`` too, while a thread running
    beside the block reads the process's env. Code that reads ``os.environ`` itself does not see
    ``env``. A cached settings accessor answers the instance it holds, and one that holds none
    keeps what it builds from ``env``: read a settings class itself inside the block.
    """
    token = _JUDGED_ENV.set(env)
    try:
        yield
    finally:
        _JUDGED_ENV.reset(token)


def settings_env() -> Mapping[str, str]:
    """The env settings are read from here: the one judged (:func:`judged_settings_env`), else ``os.environ``."""
    judged = _JUDGED_ENV.get()
    return os.environ if judged is None else judged


def reading_settings_env(env_settings: PydanticBaseSettingsSource) -> PydanticBaseSettingsSource:
    """The framework's env source ``env_settings``, holding the variables of :func:`settings_env`.

    The framework fills the source from ``os.environ`` when it makes it, so it is filled again only
    where another env is judged; every option it was made with is kept.
    """
    env = settings_env()
    if env is not os.environ:
        source = cast(EnvSettingsSource, env_settings)
        source.env_vars = parse_env_vars(env, source.case_sensitive, source.env_ignore_empty, source.env_parse_none_str)
    return env_settings
