"""Each way of the ``claude_code`` connector: a credential of it, and the files the kind places for it."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection

from ._session_runtime_fake import ENGINE_HOME

KEY_PATH = f"{ENGINE_HOME}/creds/key-files/GOOGLE_APPLICATION_CREDENTIALS"
#: Every way: the fields a credential of it holds, the files placed, and the secret ones' names.
WAYS: dict[str, tuple[dict[str, str], dict[str, str], list[str]]] = {
    "api_key": ({"anthropic_api_key": "s"}, {"ANTHROPIC_API_KEY": "s"}, ["ANTHROPIC_API_KEY"]),
    "auth_token": ({"anthropic_auth_token": "s"}, {"ANTHROPIC_AUTH_TOKEN": "s"}, ["ANTHROPIC_AUTH_TOKEN"]),
    "setup_token": ({"claude_code_oauth_token": "s"}, {"CLAUDE_CODE_OAUTH_TOKEN": "s"}, ["CLAUDE_CODE_OAUTH_TOKEN"]),
    "login": ({}, {}, []),
    "bedrock_api_key": (
        {"aws_bearer_token_bedrock": "s", "aws_region": "us-east-1"},
        {"AWS_BEARER_TOKEN_BEDROCK": "s", "AWS_REGION": "us-east-1", "CLAUDE_CODE_USE_BEDROCK": "1"},
        ["AWS_BEARER_TOKEN_BEDROCK"],
    ),
    "bedrock_aws_keys": (
        {"aws_access_key_id": "i", "aws_secret_access_key": "s", "aws_session_token": "t", "aws_region": "r"},
        {
            "AWS_ACCESS_KEY_ID": "i",
            "AWS_SECRET_ACCESS_KEY": "s",
            "AWS_SESSION_TOKEN": "t",
            "AWS_REGION": "r",
            "CLAUDE_CODE_USE_BEDROCK": "1",
        },
        ["AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"],
    ),
    "mantle_aws_keys": (
        {"aws_access_key_id": "i", "aws_secret_access_key": "s", "aws_session_token": "", "aws_region": "r"},
        {"AWS_ACCESS_KEY_ID": "i", "AWS_SECRET_ACCESS_KEY": "s", "AWS_REGION": "r", "CLAUDE_CODE_USE_MANTLE": "1"},
        ["AWS_SECRET_ACCESS_KEY"],
    ),
    "anthropic_aws_api_key": (
        {"anthropic_aws_api_key": "s", "anthropic_aws_workspace_id": "w", "aws_region": "r"},
        {
            "ANTHROPIC_AWS_API_KEY": "s",
            "ANTHROPIC_AWS_WORKSPACE_ID": "w",
            "AWS_REGION": "r",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
        },
        ["ANTHROPIC_AWS_API_KEY"],
    ),
    "anthropic_aws_keys": (
        {
            "aws_access_key_id": "i",
            "aws_secret_access_key": "s",
            "anthropic_aws_workspace_id": "w",
            "aws_region": "r",
        },
        {
            "AWS_ACCESS_KEY_ID": "i",
            "AWS_SECRET_ACCESS_KEY": "s",
            "ANTHROPIC_AWS_WORKSPACE_ID": "w",
            "AWS_REGION": "r",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
        },
        ["AWS_SECRET_ACCESS_KEY"],
    ),
    "vertex_service_account": (
        {
            "google_application_credentials": '{\n"k": 1}',
            "anthropic_vertex_project_id": "p",
            "cloud_ml_region": "us",
            "vertex_region_claude_4_5_opus": "eu",
        },
        {
            "key-files/GOOGLE_APPLICATION_CREDENTIALS": '{\n"k": 1}',
            "GOOGLE_APPLICATION_CREDENTIALS": KEY_PATH,
            "ANTHROPIC_VERTEX_PROJECT_ID": "p",
            "CLOUD_ML_REGION": "us",
            "VERTEX_REGION_CLAUDE_4_5_OPUS": "eu",
            "CLAUDE_CODE_USE_VERTEX": "1",
        },
        ["GOOGLE_APPLICATION_CREDENTIALS"],
    ),
    "google_cloud_service_account": (
        {
            "google_application_credentials": "{}",
            "anthropic_google_cloud_project": "p",
            "anthropic_google_cloud_workspace_id": "w",
        },
        {
            "key-files/GOOGLE_APPLICATION_CREDENTIALS": "{}",
            "GOOGLE_APPLICATION_CREDENTIALS": KEY_PATH,
            "ANTHROPIC_GOOGLE_CLOUD_PROJECT": "p",
            "ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID": "w",
            "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "1",
        },
        ["GOOGLE_APPLICATION_CREDENTIALS"],
    ),
    "foundry_api_key": (
        {"anthropic_foundry_api_key": "s", "anthropic_foundry_resource": "acme"},
        {"ANTHROPIC_FOUNDRY_API_KEY": "s", "ANTHROPIC_FOUNDRY_RESOURCE": "acme", "CLAUDE_CODE_USE_FOUNDRY": "1"},
        ["ANTHROPIC_FOUNDRY_API_KEY"],
    ),
    "foundry_auth_token": (
        {"anthropic_foundry_auth_token": "s", "anthropic_foundry_resource": "acme"},
        {"ANTHROPIC_FOUNDRY_AUTH_TOKEN": "s", "ANTHROPIC_FOUNDRY_RESOURCE": "acme", "CLAUDE_CODE_USE_FOUNDRY": "1"},
        ["ANTHROPIC_FOUNDRY_AUTH_TOKEN"],
    ),
    "bedrock_gateway": (
        {"anthropic_bedrock_base_url": "https://a.example", "anthropic_auth_token": "s"},
        {
            "ANTHROPIC_BEDROCK_BASE_URL": "https://a.example",
            "ANTHROPIC_AUTH_TOKEN": "s",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        },
        ["ANTHROPIC_AUTH_TOKEN"],
    ),
    "mantle_gateway": (
        {"anthropic_bedrock_mantle_base_url": "https://a.example", "anthropic_auth_token": ""},
        {
            "ANTHROPIC_BEDROCK_MANTLE_BASE_URL": "https://a.example",
            "CLAUDE_CODE_USE_MANTLE": "1",
            "CLAUDE_CODE_SKIP_MANTLE_AUTH": "1",
        },
        [],
    ),
    "anthropic_aws_gateway": (
        {"anthropic_aws_base_url": "https://a.example", "anthropic_aws_workspace_id": "w"},
        {
            "ANTHROPIC_AWS_BASE_URL": "https://a.example",
            "ANTHROPIC_AWS_WORKSPACE_ID": "w",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
            "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH": "1",
        },
        [],
    ),
    "vertex_gateway": (
        {"anthropic_vertex_base_url": "https://a.example", "anthropic_vertex_project_id": "p", "cloud_ml_region": "r"},
        {
            "ANTHROPIC_VERTEX_BASE_URL": "https://a.example",
            "ANTHROPIC_VERTEX_PROJECT_ID": "p",
            "CLOUD_ML_REGION": "r",
            "CLAUDE_CODE_USE_VERTEX": "1",
            "CLAUDE_CODE_SKIP_VERTEX_AUTH": "1",
        },
        [],
    ),
    "google_cloud_gateway": (
        {"anthropic_google_cloud_base_url": "https://a.example", "anthropic_google_cloud_project": "p"},
        {
            "ANTHROPIC_GOOGLE_CLOUD_BASE_URL": "https://a.example",
            "ANTHROPIC_GOOGLE_CLOUD_PROJECT": "p",
            "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "1",
            "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH": "1",
        },
        [],
    ),
    "foundry_gateway": (
        {"anthropic_foundry_base_url": "https://a.example", "anthropic_foundry_api_key": "s"},
        {
            "ANTHROPIC_FOUNDRY_BASE_URL": "https://a.example",
            "ANTHROPIC_FOUNDRY_API_KEY": "s",
            "CLAUDE_CODE_USE_FOUNDRY": "1",
        },
        ["ANTHROPIC_FOUNDRY_API_KEY"],
    ),
}


#: A gateway way whose key is empty: the fields, and the files placed, its provider's sign-in off.
KEYLESS_FOUNDRY_GATEWAY: tuple[dict[str, str], dict[str, str]] = (
    {"anthropic_foundry_base_url": "https://a.example", "anthropic_foundry_api_key": ""},
    {
        "ANTHROPIC_FOUNDRY_BASE_URL": "https://a.example",
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": "1",
    },
)


def connection(
    way: str = "api_key",
    fields: Mapping[str, str] | None = None,
    *,
    access_token: str | None = None,
    connection_id: str = "c-1",
) -> ResolvedConnection:
    return ResolvedConnection(
        id=connection_id,
        connector_id="claude_code",
        connector_display_name="Claude Code",
        way=way,
        kind="form" if access_token is None else "oauth",
        owner="alice",
        shared=False,
        enabled_sub_services=[],
        single=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential=ConnectionCredential(
            access_token=None if access_token is None else SecretStr(access_token),
            fields={key: SecretStr(value) for key, value in (fields or {}).items()},
        ),
    )
