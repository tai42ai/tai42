"""Settings for the hosted UI: where the built Studio app lives, and the page addresses it serves.

Follows the ``metrics_settings`` precedent — a ``TaiBaseSettings`` subclass plus a
``@settings_cache`` accessor, so a reload re-reads it and tests monkeypatch the
accessor. The dist path is a per-deployment/env concern (like the metrics ports),
NOT manifest content: it is deliberately NOT the contract Manifest's ``static_dir``
field, so the two static-dir concepts stay separate.
"""

import re
from typing import ClassVar

from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import SettingsConfigDict
from tai42_contract.app import HostedUiPaths
from tai42_kit.settings import TaiBaseSettings, settings_cache


class PluginsSettings(TaiBaseSettings):
    """Settings for the Studio-plugin SPA host — where the built Studio app dist lives."""

    studio_dist_path: str | None = Field(
        default=None,
        description=(
            "Path of the built Studio web app directory this deployment serves; unset serves no Studio, and its pages "
            "answer 404."
        ),
    )


@settings_cache
def plugins_settings() -> PluginsSettings:
    """Return the process-wide :class:`PluginsSettings`, cached after first load."""
    return PluginsSettings()


_URL_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")

SAME_ORIGIN_PATH_RE = re.compile(r"/[A-Za-z0-9_\-./?=&%]*")
"""A same-origin page path (fullmatch, and never ``//``): the characters a composed address keeps as they are.

``//host`` is a protocol-relative URL a browser treats as another origin; a ``#`` or a space would
cut or break the address built from the path.
"""


def is_same_origin_path(value: str) -> bool:
    """Whether ``value`` is a same-origin page path by :data:`SAME_ORIGIN_PATH_RE`."""
    return SAME_ORIGIN_PATH_RE.fullmatch(value) is not None and not value.startswith("//")


# What a composed link appends to each path that must carry no query of its own.
_APPENDED_TO_PATH = {
    "login_path": "an invite link appends its own query",
    "connectors_path": "a connector's page appends its id",
    "sessions_path": "a session's page appends its id",
    "authorize_path": "a sign-in request appends its own query",
}


class HostedUiSettings(TaiBaseSettings):
    """``HOSTED_UI_*``: the page addresses of the hosted UI this deployment serves.

    Claim links, invite links, the OAuth redirect URI, the connectors landing page, a connector's page
    (``<connectors_path>/<connector id>``, where a session's connect question leads), a session's
    page (``<sessions_path>/<session id>``, where a session's ask is answered) and the consent page
    (``<authorize_path>?request=<id>``, where a person approves an application's sign-in request) are
    composed from these, so a hosted UI that serves its pages elsewhere declares it here.
    ``oauth_callback_path`` is registered with external OAuth providers: changing it registers
    a new dynamic client per origin, and every hand-registered app must allow the new address.
    """

    model_config = SettingsConfigDict(env_prefix="HOSTED_UI_")
    env_prefix_owned: ClassVar[bool] = True

    login_path: str = Field(
        default="/login", description="Path of the hosted UI's login page; claim links point at it."
    )
    claim_fragment_key: str = Field(
        default="claim", description="URL fragment key a claim link carries its token under, after the login path."
    )
    invite_query_key: str = Field(
        default="invite", description="Query parameter an invite link carries its token under."
    )
    oauth_callback_path: str = Field(
        default="/oauth-bridge.html",
        description=(
            "Path of the hosted UI page OAuth providers redirect back to; changing it needs every hand-registered "
            "OAuth app to allow the new address."
        ),
    )
    connectors_path: str = Field(
        default="/connectors",
        description=(
            "Path of the hosted UI's connectors page, where a Connect flow lands; a link to a connector opens it."
        ),
    )
    sessions_path: str = Field(
        default="/sessions", description="Path of the hosted UI's sessions page; a link to a session opens it."
    )
    authorize_path: str = Field(
        default="/authorize",
        description=(
            "Path of the hosted UI's consent page, where a person approves an application's request to sign in as "
            "them; an authorization server sends the browser there."
        ),
    )

    @field_validator("login_path", "oauth_callback_path", "connectors_path", "sessions_path", "authorize_path")
    @classmethod
    def _same_origin_path(cls, value: str, info: ValidationInfo) -> str:
        name = f"HOSTED_UI_{str(info.field_name).upper()}"
        if not is_same_origin_path(value):
            raise ValueError(
                f"{name} must be a same-origin path of [A-Za-z0-9_\\-./?=&%] (start with '/', not '//'): {value!r}"
            )
        return value

    @field_validator("login_path", "connectors_path", "sessions_path", "authorize_path")
    @classmethod
    def _path_carries_no_query(cls, value: str, info: ValidationInfo) -> str:
        if "?" in value:
            name = f"HOSTED_UI_{str(info.field_name).upper()}"
            raise ValueError(f"{name} must carry no '?' ({_APPENDED_TO_PATH[str(info.field_name)]}): {value!r}")
        return value

    @field_validator("claim_fragment_key", "invite_query_key")
    @classmethod
    def _url_key(cls, value: str, info: ValidationInfo) -> str:
        if _URL_KEY_RE.fullmatch(value) is None:
            raise ValueError(f"HOSTED_UI_{str(info.field_name).upper()} must match [A-Za-z0-9_-]+")
        return value

    def paths(self) -> HostedUiPaths:
        """The declared addresses as the contract value plugins read through ``tai42_app.http.hosted_ui()``."""
        return HostedUiPaths(
            login_path=self.login_path,
            claim_fragment_key=self.claim_fragment_key,
            invite_query_key=self.invite_query_key,
            oauth_callback_path=self.oauth_callback_path,
            connectors_path=self.connectors_path,
            authorize_path=self.authorize_path,
        )


@settings_cache
def hosted_ui_settings() -> HostedUiSettings:
    """Return the process-wide :class:`HostedUiSettings`, cached after first load."""
    return HostedUiSettings()


def check_hosted_ui_settings() -> None:
    """Read the declaration at boot and on every reload, so a malformed value refuses there, naming the setting.

    Its readers sit behind public doors (the login page, a Connect) that would otherwise fail on first use.
    """
    hosted_ui_settings()
