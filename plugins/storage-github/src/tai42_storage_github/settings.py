"""Settings for the GitHub storage backend (``STORAGE_GITHUB_`` env vars).

The token is a :class:`~pydantic.SecretStr` so it never surfaces in a repr, log,
or traceback.
"""

from __future__ import annotations

from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class GithubStorageSettings(TaiBaseSettings):
    """``STORAGE_GITHUB_*`` credentials, repo target, REST base URLs, and connection pool sizing."""

    model_config = SettingsConfigDict(env_prefix="STORAGE_GITHUB_")

    username: str | None = Field(
        default=None, description="GitHub owner (user or organization) of the storage repository. Required."
    )
    repo: str | None = Field(default=None, description="Name of the GitHub repository used as storage. Required.")
    branch: str = Field(default="main", description="Branch files are read from and written to.")
    token: SecretStr | None = Field(
        default=None,
        description=(
            "GitHub token used for every call; unset sends calls without one, which reaches only a public repository "
            "for reads."
        ),
    )
    raw_base_url: str = Field(
        default="https://raw.githubusercontent.com/{username}/{repo}/{commit}",
        description=(
            "URL template for raw file reads, with {username}, {repo} and {commit} placeholders; change it only to "
            "point at a test stand-in."
        ),
    )
    contents_api_url: str = Field(
        default="https://api.github.com/repos/{username}/{repo}/contents",
        description=(
            "URL template of the GitHub contents API, with {username} and {repo} placeholders; change it only to point "
            "at a test stand-in."
        ),
    )
    ref_api_url: str = Field(
        default="https://api.github.com/repos/{username}/{repo}/git/ref/heads/{branch}",
        description=(
            "URL template of the GitHub branch-ref API, with {username}, {repo} and {branch} placeholders; change it "
            "only to point at a test stand-in."
        ),
    )
    trees_api_url: str = Field(
        default="https://api.github.com/repos/{username}/{repo}/git/trees/{branch}",
        description=(
            "URL template of the GitHub trees API, with {username}, {repo} and {branch} placeholders; change it only "
            "to point at a test stand-in."
        ),
    )
    timeout_total: float = Field(default=15.0, description="Longest one call to GitHub may take, in seconds.")
    max_connections: int = Field(default=200, description="Most open connections to GitHub.")
    max_keepalive_connections: int = Field(
        default=50, description="Most idle connections to GitHub kept open for reuse."
    )
    keepalive_expiry: float = Field(
        default=300.0, description="Seconds an idle connection to GitHub is kept open for reuse."
    )


@settings_cache
def github_storage_settings() -> GithubStorageSettings:
    """The cached :class:`GithubStorageSettings` for this process."""
    return GithubStorageSettings()
