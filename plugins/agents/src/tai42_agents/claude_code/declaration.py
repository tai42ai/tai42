"""What the ``claude_code`` kind declares of itself to the platform: its names, its engine's hosts, its environment."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from tai42_contract.agent_kinds import KindCapabilities
from tai42_contract.sandbox.models import PreparedEnvironment, PreparedEnvironmentPackages
from tai42_contract.sessions import AgentTemplate, SessionRecord

from tai42_agents.claude_code.connector import CONNECTOR, KIND_NAME
from tai42_agents.claude_code.settings import (
    CONNECTIONS_SETTING,
    ENV_PREFIX,
    SIGNIN_FALLBACK_SETTING,
    deployment_settings,
)
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

#: The image user's home, where the home disk mounts: one path for the base image and a template's own.
HOME_PATH = "/home/sandbox"

#: The engine's own directory in the home.
ENGINE_HOME = f"{HOME_PATH}/.tai42"

#: The hosts the engine dials whatever the credential: the model service, the sign-in, and the token
#: hosts of the ways whose host follows no field.
FIXED_ENGINE_HOSTS = (
    "api.anthropic.com",
    "platform.claude.com",
    "oauth2.googleapis.com",
    "www.googleapis.com",
    "claude.googleapis.com",
    "login.microsoftonline.com",
)


def _model_service_host(settings: dict[str, Any]) -> str | None:
    """The host the deployment's Claude Code ``settings`` send the model calls to; ``None`` where they name none."""
    address = settings.get("env", {}).get("ANTHROPIC_BASE_URL")
    if not address:
        return None
    try:
        host = urlsplit(address).hostname if isinstance(address, str) else None
    except ValueError:
        host = None
    if not host:
        raise ValueError(f"{ENV_PREFIX}SETTINGS: env.ANTHROPIC_BASE_URL is not a URL that names a host")
    return host


class ClaudeCodeDeclaration:
    """The members of the kind the platform reads without a session."""

    name: str = KIND_NAME
    capabilities: KindCapabilities = KindCapabilities(images=True, structured_output=True, custom_image=True)
    kind_settings_schema: type[ClaudeCodeKindSettings] = ClaudeCodeKindSettings
    skills_path: str = ".claude/skills"
    connections_setting: str | None = CONNECTIONS_SETTING
    signin_connector: str | None = CONNECTOR.id
    signin_fallback_setting: str | None = SIGNIN_FALLBACK_SETTING
    remove: Callable[[SessionRecord], Awaitable[None]] | None = None
    state_lifetime_seconds: Callable[[], int] | None = None

    @property
    def credential_settings(self) -> list[str]:
        """None: the connections and the sign-in's fall-back are declared in members of their own."""
        return []

    def engine_hosts(self) -> list[str]:
        """The fixed hosts and the one the deployment's Claude Code settings name, as they now read."""
        host = _model_service_host(deployment_settings().settings or {})
        return list(dict.fromkeys([*FIXED_ENGINE_HOSTS, *([] if host is None else [host])]))

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        """The template's image, else the kind's base image, with the template's packages."""
        wanted = template.environment
        return PreparedEnvironment(
            base_image=deployment_settings().base_image if wanted.image is None else wanted.image,
            packages=wanted.packages or PreparedEnvironmentPackages(),
            home_path=HOME_PATH,
        )


__all__ = ["ENGINE_HOME", "FIXED_ENGINE_HOSTS", "HOME_PATH", "ClaudeCodeDeclaration"]
