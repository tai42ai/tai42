"""The deployment's settings of the ``claude_code`` kind: the ones that do not hold refuse a template's check and an
open, each reason under its setting's name; the engine's address among them is an engine host; and the fall-back
credential and the shared connections are stored only as values the kind can be given."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_setup import close, template
from tai42_e2e.signin_fallback import fallback_credential
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_computes import created_hosts
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING

from ._claude_support import CLAUDE_CODE, SCRIPTED_LEG, claude_session, signed_in

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "process:restart", "mutable"),
    SCRIPTED_LEG,
]

_FALLBACK = "TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL"
_CONNECTIONS = "TAI_AGENTS_CLAUDE_CONNECTIONS"
_BEDROCK_WAYS = '"Amazon Bedrock API key", "Amazon Bedrock with AWS access keys", "Amazon Bedrock through a gateway"'


async def test_settings_that_do_not_hold_refuse_a_template_s_check_and_an_open_each_by_its_name(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE)
    bare_tag = "registry.acme.test/assistant:latest"
    values = {
        "TAI_AGENTS_CLAUDE_BASE_IMAGE": bare_tag,
        "TAI_AGENTS_CLAUDE_SETTINGS": json.dumps(
            {
                "env": {
                    "ANTHROPIC_API_KEY": "acme",
                    "AWS_PROFILE": "work",
                    "ANTHROPIC_VERTEX_BASE_URL": "https://gateway.acme.test",
                    "CLAUDE_CODE_USE_BEDROCK": "1",
                    "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
                },
                "apiKeyHelper": "print-a-key",
            }
        ),
    }
    reasons = [
        "BASE_IMAGE: claude_code base image must be a digest reference '<name>@sha256:<64 hex>', not a bare tag: "
        f"{bare_tag}",
        "SETTINGS: env.ANTHROPIC_API_KEY: a variable that decides the model credential; "
        "a turn runs under one model credential",
        "SETTINGS: env.AWS_PROFILE: a variable that decides the model credential; "
        "a turn runs under one model credential",
        "SETTINGS: env.ANTHROPIC_VERTEX_BASE_URL: a field of the credential's way; the way carries it, never a setting",
        "SETTINGS: env.CLAUDE_CODE_USE_BEDROCK: the provider is the credential's way; connect with one of these ways "
        f"instead: {_BEDROCK_WAYS}",
        "SETTINGS: env.CLAUDE_CODE_SKIP_BEDROCK_AUTH: the provider is the credential's way; connect with one of these "
        'ways instead: "Amazon Bedrock through a gateway"',
        "SETTINGS: apiKeyHelper: apiKeyHelper is a second model credential; a turn runs under one",
    ]
    refusal = f"agent kind {CLAUDE_CODE}: these deployment settings do not hold: " + "; ".join(
        f"TAI_AGENTS_CLAUDE_{reason}" for reason in reasons
    )
    # A template that asks for a bounded setting has the deployment's bound read.
    checked = {"kind": CLAUDE_CODE, "instructions": "Answer in one line.", "kind_settings": {"max_turns": 5}}
    with deployment_settings(stack, values):
        assert await refusal_of(api, "POST", "/api/agents/validate", json=checked) == (503, refusal)
        assert await refusal_of(api, "POST", "/api/sessions", json={"agent": agent}) == (
            503,
            f"agent kind {CLAUDE_CODE} declares no valid engine hosts: {refusal}",
        )


@pytest.mark.needs("files")
async def test_the_engine_hosts_hold_the_deployment_s_address_and_never_a_template_s(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    settings = json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://models.acme.test/v1"}})
    with deployment_settings(stack, {"TAI_AGENTS_CLAUDE_SETTINGS": settings}):
        asked = {"settings": {"env": {"ANTHROPIC_BASE_URL": "https://elsewhere.acme.test"}}}
        session_id = await claude_session(api, uniq, kind_settings=asked)
        assert created_hosts(stack.config.env[ROOT_SETTING], session_id, "engine_hosts") == [
            "api.anthropic.com",
            "platform.claude.com",
            "oauth2.googleapis.com",
            "www.googleapis.com",
            "claude.googleapis.com",
            "login.microsoftonline.com",
            "models.acme.test",
        ]
        await close(api, session_id)


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        ("acme-key", " must be an object {way, fields}"),
        (
            fallback_credential("paste", {}),
            ": no way paste; the ways are api_key, auth_token, setup_token, login, bedrock_api_key, "
            "bedrock_aws_keys, mantle_aws_keys, anthropic_aws_api_key, anthropic_aws_keys, vertex_service_account, "
            "google_cloud_service_account, foundry_api_key, foundry_auth_token, bedrock_gateway, mantle_gateway, "
            "anthropic_aws_gateway, vertex_gateway, google_cloud_gateway, foundry_gateway",
        ),
        (fallback_credential("login", {}), ": way login holds nothing the deployment can set"),
        (fallback_credential("api_key", {}), ": way api_key requires anthropic_api_key"),
        (
            fallback_credential("api_key", {"anthropic_api_key": "acme", "aws_region": "eu-west-1"}),
            ": aws_region is not a field of way api_key",
        ),
    ],
)
async def test_a_fall_back_value_that_is_no_credential_of_the_connector_is_refused_and_not_stored(
    claude_agent_stack: TaiStack, value: str, refusal: str
) -> None:
    api = claude_agent_stack.api()
    answer = await api.post("/api/config/env", json={"env": {_FALLBACK: value}}, expect=400)
    assert answer == {"error": f"{_FALLBACK}{refusal}"}
    assert _FALLBACK not in (await api.get("/api/config/env"))["env"]


@pytest.mark.parametrize(
    ("entries", "refusal"),
    [
        (
            [{"connection_id": "first", "env": "ACME_TOKEN"}, {"connection_id": "second", "env": "ACME_TOKEN"}],
            "env ACME_TOKEN is named twice",
        ),
        (
            [{"connection_id": "first", "env": "ANTHROPIC_API_KEY"}],
            "env ANTHROPIC_API_KEY decides the engine's credential or provider; "
            "a turn takes those from its sign-in alone",
        ),
        (
            [{"connection_id": "first", "env": "CLAUDE_CODE_USE_BEDROCK"}],
            "env CLAUDE_CODE_USE_BEDROCK decides the engine's credential or provider; "
            "a turn takes those from its sign-in alone",
        ),
    ],
)
async def test_a_connections_value_the_kind_cannot_place_is_refused_and_not_stored(
    claude_agent_stack: TaiStack, entries: list[dict[str, str]], refusal: str
) -> None:
    api = claude_agent_stack.api()
    answer = await api.post("/api/config/env", json={"env": {_CONNECTIONS: json.dumps(entries)}}, expect=400)
    assert answer == {"error": f"{_CONNECTIONS}: {refusal}"}
    assert _CONNECTIONS not in (await api.get("/api/config/env"))["env"]
