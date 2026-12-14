"""The sign-in connector of the ``claude_code`` kind over the connect seam: the ways its directory entry offers, a
connection made by each way through the CLI, a reconnect under another way, the connects it refuses, and the hosts a
session's create carries for its owner's way."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.connections import connections_of, connector_directory, start_connect
from tai42_e2e.httpapi import refusal_of
from tai42_e2e.session_driving import close, person, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai
from tai42_e2e_fixtures.sandbox_computes import created_hosts
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING

from ._claude_support import CLAUDE_CODE, claude_session

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code")

#: Each way's label, in the order the connector declares them.
_LABELS = {
    "api_key": "API key (Remote Control needs the full login)",
    "auth_token": "Bearer token (an Anthropic or gateway token)",
    "setup_token": "Setup token (Remote Control needs the full login)",
    "login": "Claude sign-in (Remote Control available)",
    "bedrock_api_key": "Amazon Bedrock API key",
    "bedrock_aws_keys": "Amazon Bedrock with AWS access keys",
    "mantle_aws_keys": "Amazon Bedrock Mantle with AWS access keys",
    "anthropic_aws_api_key": "Claude Platform on AWS API key",
    "anthropic_aws_keys": "Claude Platform on AWS with AWS access keys",
    "vertex_service_account": "Google Cloud Agent Platform service account",
    "google_cloud_service_account": "Claude Models on Google Cloud service account",
    "foundry_api_key": "Microsoft Foundry API key",
    "foundry_auth_token": "Microsoft Foundry Entra token",
    "bedrock_gateway": "Amazon Bedrock through a gateway",
    "mantle_gateway": "Amazon Bedrock Mantle through a gateway",
    "anthropic_aws_gateway": "Claude Platform on AWS through a gateway",
    "vertex_gateway": "Google Cloud Agent Platform through a gateway",
    "google_cloud_gateway": "Claude Models on Google Cloud through a gateway",
    "foundry_gateway": "Microsoft Foundry through a gateway",
}

_GATEWAY = "https://gateway.acme.test/models"
_AWS_KEYS = {"aws_access_key_id": "acme-id", "aws_secret_access_key": "acme-secret", "aws_region": "eu-west-1"}
_SERVICE_ACCOUNT = {"google_application_credentials": '{"type": "service_account"}'}
_VERTEX = {**_SERVICE_ACCOUNT, "anthropic_vertex_project_id": "acme-project"}

#: The fields each way requires.
_REQUIRED_FIELDS = {
    "api_key": {"anthropic_api_key": "acme"},
    "auth_token": {"anthropic_auth_token": "acme"},
    "setup_token": {"claude_code_oauth_token": "acme"},
    "login": {},
    "bedrock_api_key": {"aws_bearer_token_bedrock": "acme", "aws_region": "eu-west-1"},
    "bedrock_aws_keys": _AWS_KEYS,
    "mantle_aws_keys": _AWS_KEYS,
    "anthropic_aws_api_key": {
        "anthropic_aws_api_key": "acme",
        "anthropic_aws_workspace_id": "acme-workspace",
        "aws_region": "eu-west-1",
    },
    "anthropic_aws_keys": {**_AWS_KEYS, "anthropic_aws_workspace_id": "acme-workspace"},
    "vertex_service_account": {**_VERTEX, "cloud_ml_region": "global"},
    "google_cloud_service_account": {
        **_SERVICE_ACCOUNT,
        "anthropic_google_cloud_project": "acme-project",
        "anthropic_google_cloud_workspace_id": "acme-workspace",
    },
    "foundry_api_key": {"anthropic_foundry_api_key": "acme", "anthropic_foundry_resource": "acme"},
    "foundry_auth_token": {"anthropic_foundry_auth_token": "acme", "anthropic_foundry_resource": "acme"},
    "bedrock_gateway": {"anthropic_bedrock_base_url": _GATEWAY},
    "mantle_gateway": {"anthropic_bedrock_mantle_base_url": _GATEWAY},
    "anthropic_aws_gateway": {"anthropic_aws_base_url": _GATEWAY, "anthropic_aws_workspace_id": "acme-workspace"},
    "vertex_gateway": {
        "anthropic_vertex_base_url": _GATEWAY,
        "anthropic_vertex_project_id": "acme-project",
        "cloud_ml_region": "global",
    },
    "google_cloud_gateway": {
        "anthropic_google_cloud_base_url": _GATEWAY,
        "anthropic_google_cloud_project": "acme-project",
    },
    "foundry_gateway": {"anthropic_foundry_base_url": _GATEWAY},
}


async def test_the_directory_offers_each_way_by_its_label_in_order(claude_agent_stack: TaiStack) -> None:
    entry = (await connector_directory(claude_agent_stack.api()))[CLAUDE_CODE]
    assert [(way["id"], way["label"]) for way in entry["ways"]] == list(_LABELS.items())


def _tai(stack: TaiStack, token: str, cwd: Path, *args: str) -> dict[str, Any]:
    """What a ``tai`` command run as ``token``'s caller prints, read as JSON, once it succeeded."""
    ran = run_tai(stack.origin(stack.port_a), token, cwd, *args)
    assert ran.returncode == 0, ran.stderr
    printed: dict[str, Any] = json.loads(ran.stdout)
    return printed


def _field_options(fields: dict[str, str]) -> list[str]:
    return [option for key, value in fields.items() for option in ("--field", f"{key}={value}")]


@pytest.mark.parametrize("way", list(_REQUIRED_FIELDS))
async def test_a_person_connects_by_each_way_through_the_cli_with_the_fields_it_requires(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path, way: str
) -> None:
    stack = claude_agent_stack
    key = person_key(stack, uniq)
    connect = ["connections", "connect", CLAUDE_CODE, "--way", way, *_field_options(_REQUIRED_FIELDS[way])]
    record = _tai(stack, key.token, tmp_path, *connect)
    (connection,) = await connections_of(key.api(stack.base_url()), CLAUDE_CODE)
    assert (connection["connection_id"], connection["way"]) == (record["connection_id"], way)


async def test_a_reconnect_through_the_cli_under_another_way_re_makes_the_connection(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = claude_agent_stack
    key = person_key(stack, uniq)
    record = await start_connect(
        key.api(stack.base_url()), CLAUDE_CODE, way="api_key", fields=_REQUIRED_FIELDS["api_key"]
    )
    reconnect = ["connections", "reconnect", record["connection_id"], "--way", "auth_token"]
    remade = _tai(stack, key.token, tmp_path, *reconnect, *_field_options(_REQUIRED_FIELDS["auth_token"]))
    assert (remade["connection_id"], remade["way"]) == (record["connection_id"], "auth_token")
    (connection,) = await connections_of(key.api(stack.base_url()), CLAUDE_CODE)
    assert (connection["connection_id"], connection["way"]) == (record["connection_id"], "auth_token")


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        (
            {"fields": {"anthropic_api_key": "acme"}},
            f"connector {CLAUDE_CODE} declares 19 ways; name one in way: "
            + ", ".join(f"{way} ({label})" for way, label in _LABELS.items()),
        ),
        ({"way": "paste", "fields": {}}, f"connector {CLAUDE_CODE} declares no way paste"),
        ({"way": "api_key", "fields": {}}, "anthropic_api_key is required"),
        (
            {"way": "api_key", "fields": {"anthropic_api_key": "acme", "anthropic_auth_token": "acme"}},
            "anthropic_auth_token is not a field of way api_key",
        ),
    ],
)
async def test_a_connect_that_is_no_one_way_s_credential_is_refused(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], body: dict[str, object], refusal: str
) -> None:
    api = person(claude_agent_stack, uniq)
    asked = {"connector_id": CLAUDE_CODE, **body}
    assert await refusal_of(api, "POST", "/api/connections/start", json=asked) == (400, refusal)
    assert await connections_of(api, CLAUDE_CODE) == []


@pytest.mark.needs("files")
@pytest.mark.parametrize(
    ("way", "fields", "hosts"),
    [
        ("api_key", {}, []),
        ("bedrock_aws_keys", {}, ["bedrock-runtime.eu-west-1.amazonaws.com"]),
        ("mantle_aws_keys", {}, ["bedrock-mantle.eu-west-1.api.aws"]),
        ("vertex_service_account", {"cloud_ml_region": "global"}, ["aiplatform.googleapis.com"]),
        ("vertex_service_account", {"cloud_ml_region": "us"}, ["aiplatform.us.rep.googleapis.com"]),
        ("vertex_service_account", {"cloud_ml_region": "us-east5"}, ["us-east5-aiplatform.googleapis.com"]),
        (
            "vertex_service_account",
            {"vertex_region_claude_5_opus": "europe-west1"},
            ["aiplatform.googleapis.com", "europe-west1-aiplatform.googleapis.com"],
        ),
        ("foundry_api_key", {}, ["acme.services.ai.azure.com"]),
        ("foundry_gateway", {}, ["gateway.acme.test"]),
    ],
)
async def test_a_session_s_create_carries_the_hosts_of_its_owner_s_way(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], way: str, fields: dict[str, str], hosts: list[str]
) -> None:
    stack = claude_agent_stack
    api = person(stack, uniq)
    await start_connect(api, CLAUDE_CODE, way=way, fields={**_REQUIRED_FIELDS[way], **fields})
    session_id = await claude_session(api, uniq)
    assert created_hosts(stack.config.env[ROOT_SETTING], session_id, "way_hosts") == hosts
    await close(api, session_id)
