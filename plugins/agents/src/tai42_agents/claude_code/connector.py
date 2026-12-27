"""The ``claude_code`` sign-in connector, and what the kind itself knows of each of its ways.

The connector block — the ways, their fields and their hosts — is the plugin descriptor's, read back
from the packaged copy. Beside it stand the kind's own facts of a way: the variables it places next to
the fields, and the fields the engine reads as a file's path. The two are joined at import, and every
variable a sign-in way owns is computed from them.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.plugins import PluginItemKind, PluginSpec
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME, parse_plugin_spec

KIND_NAME = "claude_code"

#: The Claude Code settings that run a command for a model credential.
COMMAND_SETTINGS = ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh")

# The variables by which Claude Code and its providers' libraries read a model credential, find one or leave the
# stored login unread, beside the ways' own.
_OTHER_CREDENTIAL_VARIABLES = frozenset(
    {
        "ANTHROPIC_CONFIG_DIR",
        "ANTHROPIC_FEDERATION_RULE_ID",
        "ANTHROPIC_IDENTITY_TOKEN",
        "ANTHROPIC_IDENTITY_TOKEN_FILE",
        "ANTHROPIC_ORGANIZATION_ID",
        "ANTHROPIC_PROFILE",
        "ANTHROPIC_SCOPE",
        "ANTHROPIC_SERVICE_ACCOUNT_ID",
        "ANTHROPIC_WORKSPACE_ID",
        "AWS_CONFIG_FILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_LOGIN_CACHE_DIRECTORY",
        "AWS_PROFILE",
        "AWS_ROLE_ARN",
        "AWS_ROLE_SESSION_NAME",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AZURE_AUTHORITY_HOST",
        "AZURE_CLIENT_CERTIFICATE_PASSWORD",
        "AZURE_CLIENT_CERTIFICATE_PATH",
        "AZURE_CLIENT_ID",
        "AZURE_CLIENT_SECRET",
        "AZURE_FEDERATED_TOKEN_FILE",
        "AZURE_PASSWORD",
        "AZURE_POD_IDENTITY_AUTHORITY_HOST",
        "AZURE_TENANT_ID",
        "AZURE_TOKEN_CREDENTIALS",
        "AZURE_USERNAME",
        "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
        "CLAUDE_CODE_FEDERATION_CACHE_DIR",
        "CLAUDE_CODE_GATEWAY_TOKEN_FILE_DESCRIPTOR",
        "CLAUDE_CODE_SESSION_ACCESS_TOKEN",
        "CLAUDE_CODE_SIMPLE",
        "CLAUDE_CODE_WEBSOCKET_AUTH_FILE_DESCRIPTOR",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_SESSION_INGRESS_TOKEN_FILE",
        "IDENTITY_ENDPOINT",
        "IDENTITY_HEADER",
        "METADATA_SERVER_DETECTION",
        "MSI_ENDPOINT",
        "MSI_SECRET",
    }
)
_CREDENTIAL_PREFIXES = (
    "AWS_BEARER_TOKEN_",
    "AWS_CONTAINER_",
    "AWS_EC2_METADATA_",
    "CLAUDE_CODE_HOST_",
    "CLAUDE_CODE_OAUTH_",
    "GCE_METADATA_",
    "GOOGLE_EXTERNAL_ACCOUNT_",
)
# Those that choose or address the model's provider, beside the ways' own.
_OTHER_PROVIDER_VARIABLES = frozenset(
    {
        "ANTHROPIC_UNIX_SOCKET",
        "AWS_DEFAULT_REGION",
        "CLAUDE_CODE_API_BASE_URL",
        "CLAUDE_CODE_CUSTOM_OAUTH_URL",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
        "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH",
        "CLAUDE_CODE_USE_GATEWAY",
        "GCLOUD_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_QUOTA_PROJECT",
    }
)
_PROVIDER_PREFIXES = ("ANTHROPIC_FOUNDRY_", "AWS_ENDPOINT_URL", "VERTEX_REGION_")


@dataclass(frozen=True, slots=True)
class WayPlacing:
    """The variables a way places, each as ``1``, beside its fields.

    ``switch`` selects the provider. ``skip_auth`` turns the provider's own authentication off; with
    ``skip_auth_without`` it is placed only where the credential holds no value for that field.
    """

    switch: str | None = None
    skip_auth: str | None = None
    skip_auth_without: str | None = None

    @property
    def variables(self) -> tuple[str, ...]:
        """Every variable the way may place."""
        return tuple(name for name in (self.switch, self.skip_auth) if name is not None)

    def placed(self, fields: Mapping[str, str]) -> dict[str, str]:
        """The variables the way places beside a credential's ``fields``."""
        names = self.variables
        if self.skip_auth_without is not None and fields.get(self.skip_auth_without):
            names = tuple(name for name in names if name != self.skip_auth)
        return dict.fromkeys(names, "1")


WAY_PLACINGS: Mapping[str, WayPlacing] = {
    "api_key": WayPlacing(),
    "auth_token": WayPlacing(),
    "setup_token": WayPlacing(),
    "login": WayPlacing(),
    "bedrock_api_key": WayPlacing(switch="CLAUDE_CODE_USE_BEDROCK"),
    "bedrock_aws_keys": WayPlacing(switch="CLAUDE_CODE_USE_BEDROCK"),
    "mantle_aws_keys": WayPlacing(switch="CLAUDE_CODE_USE_MANTLE"),
    "anthropic_aws_api_key": WayPlacing(switch="CLAUDE_CODE_USE_ANTHROPIC_AWS"),
    "anthropic_aws_keys": WayPlacing(switch="CLAUDE_CODE_USE_ANTHROPIC_AWS"),
    "vertex_service_account": WayPlacing(switch="CLAUDE_CODE_USE_VERTEX"),
    "google_cloud_service_account": WayPlacing(switch="CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD"),
    "foundry_api_key": WayPlacing(switch="CLAUDE_CODE_USE_FOUNDRY"),
    "foundry_auth_token": WayPlacing(switch="CLAUDE_CODE_USE_FOUNDRY"),
    "bedrock_gateway": WayPlacing(switch="CLAUDE_CODE_USE_BEDROCK", skip_auth="CLAUDE_CODE_SKIP_BEDROCK_AUTH"),
    "mantle_gateway": WayPlacing(switch="CLAUDE_CODE_USE_MANTLE", skip_auth="CLAUDE_CODE_SKIP_MANTLE_AUTH"),
    "anthropic_aws_gateway": WayPlacing(
        switch="CLAUDE_CODE_USE_ANTHROPIC_AWS", skip_auth="CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH"
    ),
    "vertex_gateway": WayPlacing(switch="CLAUDE_CODE_USE_VERTEX", skip_auth="CLAUDE_CODE_SKIP_VERTEX_AUTH"),
    "google_cloud_gateway": WayPlacing(
        switch="CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", skip_auth="CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH"
    ),
    "foundry_gateway": WayPlacing(
        switch="CLAUDE_CODE_USE_FOUNDRY",
        skip_auth="CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        skip_auth_without="anthropic_foundry_api_key",
    ),
}

#: The fields whose variable holds the path of a file with the value.
FILE_VALUED_KEYS = frozenset({"google_application_credentials"})


def variable_of(key: str) -> str:
    """The environment variable the engine reads the field ``key`` under."""
    return key.upper()


def shipped_connector(spec: PluginSpec) -> ConnectorDescriptor:
    """The connector the kind's item ships in ``spec``; ``ValueError`` where no such item ships one."""
    for item in spec.provides:
        if item.kind is PluginItemKind.AGENT_KIND and item.name == KIND_NAME and item.connector is not None:
            return item.connector
    raise ValueError(f"agent kind {KIND_NAME}: the plugin {spec.ref} ships no connector on an item of that name")


def declaration_refusals(
    connector: ConnectorDescriptor, placings: Mapping[str, WayPlacing], file_valued: Collection[str]
) -> list[str]:
    """What the kind's facts of the ways say against ``connector``: a way or a field only one of the two names."""
    prefix = f"agent kind {KIND_NAME}: "
    keys_by_way = {way.id: {field.key for field in way.credential.fields} for way in connector.ways}
    refusals = [f"{prefix}way {way} has no placing" for way in keys_by_way if way not in placings]
    for way, placing in placings.items():
        keys = keys_by_way.get(way)
        if keys is None:
            refusals.append(f"{prefix}a placing names way {way}, which connector {connector.id} does not declare")
        elif placing.skip_auth_without is not None and placing.skip_auth_without not in keys:
            refusals.append(f"{prefix}the placing of way {way} reads {placing.skip_auth_without}, no field of the way")
    declared = set[str]().union(*keys_by_way.values())
    refusals.extend(
        f"{prefix}file-valued {key} is a field of no way" for key in sorted(file_valued) if key not in declared
    )
    return refusals


def _joined_connector() -> ConnectorDescriptor:
    resource = files("tai42_agents").joinpath(PLUGIN_SPEC_FILENAME)
    spec = parse_plugin_spec(resource.read_bytes(), source=f"tai42_agents/{PLUGIN_SPEC_FILENAME}")
    connector = shipped_connector(spec)
    refusals = declaration_refusals(connector, WAY_PLACINGS, FILE_VALUED_KEYS)
    if refusals:
        raise ValueError("; ".join(refusals))
    return connector


CONNECTOR = _joined_connector()

_FIELDS = [field for way in CONNECTOR.ways for field in way.credential.fields]
_FIELD_VARIABLES = frozenset(variable_of(field.key) for field in _FIELDS)
_SECRET_VARIABLES = frozenset(variable_of(field.key) for field in _FIELDS if field.secret)

_SECOND_CREDENTIAL = "a variable that decides the model credential; a turn runs under one model credential"


def variable_refusal(name: str) -> str | None:
    """Why the environment variable ``name`` is the sign-in's alone; ``None`` for one that is not.

    A variable of a way is told as that way's; any other, by whether it decides the credential or the provider.
    """
    if name in _SECRET_VARIABLES:
        return _SECOND_CREDENTIAL
    if name in _FIELD_VARIABLES:
        return "a field of the credential's way; the way carries it, never a setting"
    labels = [f'"{way.label}"' for way in CONNECTOR.ways if name in WAY_PLACINGS[way.id].variables]
    if labels:
        return f"the provider is the credential's way; connect with one of these ways instead: {', '.join(labels)}"
    if name in _OTHER_CREDENTIAL_VARIABLES or name.startswith(_CREDENTIAL_PREFIXES):
        return _SECOND_CREDENTIAL
    if name in _OTHER_PROVIDER_VARIABLES or name.startswith(_PROVIDER_PREFIXES):
        return "a variable of the model's provider; the provider is the credential's way"
    return None


def engine_settings_refusals(settings: Mapping[str, Any]) -> list[str]:
    """Each entry of a Claude Code settings object that gives the engine a second credential or provider.

    A refusal leads with the entry's path in the object: ``env.<NAME>: …`` or ``<setting>: …``.
    """
    refusals: list[str] = []
    env = settings.get("env", {})
    if isinstance(env, Mapping):
        refusals.extend(f"env.{name}: {reason}" for name in env if (reason := variable_refusal(name)) is not None)
    else:
        refusals.append("env: must be an object of variables")
    refusals.extend(
        f"{setting}: {setting} is a second model credential; a turn runs under one"
        for setting in COMMAND_SETTINGS
        if setting in settings
    )
    return refusals


__all__ = [
    "COMMAND_SETTINGS",
    "CONNECTOR",
    "FILE_VALUED_KEYS",
    "KIND_NAME",
    "WAY_PLACINGS",
    "WayPlacing",
    "declaration_refusals",
    "engine_settings_refusals",
    "shipped_connector",
    "variable_of",
    "variable_refusal",
]
