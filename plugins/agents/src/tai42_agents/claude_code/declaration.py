"""What the ``claude_code`` kind declares of itself to the platform: its names, its engine's hosts, its environment."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tai42_contract.agent_kinds import ConnectionsSetting, KindCapabilities
from tai42_contract.sandbox.models import PreparedEnvironment, PreparedEnvironmentPackages
from tai42_contract.sessions import AgentTemplate, SessionRecord

from tai42_agents.claude_code.connector import CONNECTOR, KIND_NAME
from tai42_agents.claude_code.settings import (
    CONNECTIONS_SETTING,
    SIGNIN_FALLBACK_SETTING,
    ClaudeConnectionEntries,
    deployment_settings,
)
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

#: The image user's home, where the home disk mounts: one path for the base image and a template's own.
HOME_PATH = "/home/sandbox"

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


def engine_home(home: str) -> str:
    """The engine's own directory in the session's ``home``."""
    return f"{home}/.tai42"


def plugin_directory(home: str, name: str) -> str:
    """Where the engine reads the plugin that the template's kind folder ``name`` is, under the session's ``home``."""
    return f"{engine_home(home)}/plugins/{name}"


class ClaudeCodeDeclaration:
    """The members of the kind the platform reads without a session."""

    name: str = KIND_NAME
    capabilities: KindCapabilities = KindCapabilities(images=True, structured_output=True, custom_image=True)
    kind_settings_schema: type[ClaudeCodeKindSettings] = ClaudeCodeKindSettings
    skills_path: str = ".claude/skills"
    connections_setting: ConnectionsSetting | None = ConnectionsSetting(
        name=CONNECTIONS_SETTING, entries=ClaudeConnectionEntries
    )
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
        host = deployment_settings().model_service_host
        return list(dict.fromkeys([*FIXED_ENGINE_HOSTS, *([] if host is None else [host])]))

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        """The template's image, else the kind's base image, with the template's packages."""
        wanted = template.environment
        return PreparedEnvironment(
            base_image=deployment_settings().base_image if wanted.image is None else wanted.image,
            packages=wanted.packages or PreparedEnvironmentPackages(),
            home_path=HOME_PATH,
        )


__all__ = ["FIXED_ENGINE_HOSTS", "HOME_PATH", "ClaudeCodeDeclaration", "engine_home", "plugin_directory"]
