"""The ``claude_code`` sign-in connector: every way as declared, what each places, and what no other door may set."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from tai42_contract.connectors.way_hosts import HostByValue, expand_way_hosts
from tai42_contract.plugins import PluginSpec

from tai42_agents.claude_code import connector as connector_module
from tai42_agents.claude_code.connector import (
    COMMAND_SETTINGS,
    CONNECTOR,
    FILE_VALUED_KEYS,
    WAY_PLACINGS,
    WayPlacing,
    declaration_refusals,
    engine_settings_refusals,
    shipped_connector,
    variable_of,
    variable_refusal,
)

_SPEC_FILE = Path(__file__).resolve().parent.parent / "tai-plugin.yml"

# One field of a way: its variable, its label, whether it is secret, whether it is required.
Field = tuple[str, str, bool, bool]

_REGION: Field = ("AWS_REGION", "AWS region", False, True)
_OPTIONAL_REGION: Field = ("AWS_REGION", "AWS region", False, False)
_AWS_KEYS: list[Field] = [
    ("AWS_ACCESS_KEY_ID", "AWS access key ID", False, True),
    ("AWS_SECRET_ACCESS_KEY", "AWS secret access key", True, True),
    ("AWS_SESSION_TOKEN", "AWS session token", True, False),
]
_AWS_WORKSPACE: Field = ("ANTHROPIC_AWS_WORKSPACE_ID", "workspace ID", False, True)
_SERVICE_ACCOUNT: Field = ("GOOGLE_APPLICATION_CREDENTIALS", "service-account key (JSON)", True, True)
_VERTEX_PROJECT: Field = ("ANTHROPIC_VERTEX_PROJECT_ID", "Google Cloud project ID", False, True)
_VERTEX_REGION: Field = ("CLOUD_ML_REGION", "Google Cloud region", False, True)
_FOUNDRY_RESOURCE: Field = ("ANTHROPIC_FOUNDRY_RESOURCE", "resource name", False, True)
_GATEWAY_TOKEN: Field = ("ANTHROPIC_AUTH_TOKEN", "the gateway's token", True, False)

_MODEL_REGIONS = {
    "VERTEX_REGION_CLAUDE_3_5_HAIKU": "claude-3-5-haiku",
    "VERTEX_REGION_CLAUDE_3_5_SONNET": "claude-3-5-sonnet",
    "VERTEX_REGION_CLAUDE_3_7_SONNET": "claude-3-7-sonnet",
    "VERTEX_REGION_CLAUDE_4_0_OPUS": "claude-opus-4",
    "VERTEX_REGION_CLAUDE_4_0_SONNET": "claude-sonnet-4",
    "VERTEX_REGION_CLAUDE_4_1_OPUS": "claude-opus-4-1",
    "VERTEX_REGION_CLAUDE_4_5_OPUS": "claude-opus-4-5",
    "VERTEX_REGION_CLAUDE_4_5_SONNET": "claude-sonnet-4-5",
    "VERTEX_REGION_CLAUDE_4_6_OPUS": "claude-opus-4-6",
    "VERTEX_REGION_CLAUDE_4_6_SONNET": "claude-sonnet-4-6",
    "VERTEX_REGION_CLAUDE_4_7_OPUS": "claude-opus-4-7",
    "VERTEX_REGION_CLAUDE_4_8_OPUS": "claude-opus-4-8",
    "VERTEX_REGION_CLAUDE_5_OPUS": "claude-opus-5",
    "VERTEX_REGION_CLAUDE_5_SONNET": "claude-sonnet-5",
    "VERTEX_REGION_CLAUDE_5_5_OPUS": "claude-opus-5-5",
    "VERTEX_REGION_CLAUDE_5_5_SONNET": "claude-sonnet-5-5",
    "VERTEX_REGION_CLAUDE_FABLE_5": "claude-fable-5",
    "VERTEX_REGION_CLAUDE_FABLE_5_1": "claude-fable-5-1",
    "VERTEX_REGION_CLAUDE_FABLE_5_2": "claude-fable-5-2",
    "VERTEX_REGION_CLAUDE_HAIKU_4_5": "claude-haiku-4-5",
    "VERTEX_REGION_CLAUDE_HAIKU_5_5": "claude-haiku-5-5",
}
_MODEL_REGION_FIELDS: list[Field] = [
    (variable, f"Google Cloud region for {model}", False, False) for variable, model in _MODEL_REGIONS.items()
]


def _address(variable: str) -> Field:
    return (variable, "the gateway's address", False, True)


def _vertex_host(variable: str) -> HostByValue:
    key = variable.lower()
    return HostByValue(
        field=key,
        hosts={
            "global": "aiplatform.googleapis.com",
            "us": "aiplatform.us.rep.googleapis.com",
            "eu": "aiplatform.eu.rep.googleapis.com",
        },
        otherwise=f"{{{key}}}-aiplatform.googleapis.com",
    )


# Each way in the chooser's order: its id, its label, its fields, its hosts, the variables it places with no field set.
_WAYS: list[tuple[str, str, list[Field], list[Any], set[str]]] = [
    (
        "api_key",
        "API key (Remote Control needs the full login)",
        [("ANTHROPIC_API_KEY", "Anthropic API key", True, True)],
        [],
        set(),
    ),
    (
        "auth_token",
        "Bearer token (an Anthropic or gateway token)",
        [("ANTHROPIC_AUTH_TOKEN", "Bearer token", True, True)],
        [],
        set(),
    ),
    (
        "setup_token",
        "Setup token (Remote Control needs the full login)",
        [
            (
                "CLAUDE_CODE_OAUTH_TOKEN",
                "The token `claude setup-token` prints on your machine (a Claude subscription)",
                True,
                True,
            )
        ],
        [],
        set(),
    ),
    ("login", "Claude sign-in (Remote Control available)", [], [], set()),
    (
        "bedrock_api_key",
        "Amazon Bedrock API key",
        [("AWS_BEARER_TOKEN_BEDROCK", "Bedrock API key", True, True), _REGION],
        ["bedrock-runtime.{aws_region}.amazonaws.com"],
        {"CLAUDE_CODE_USE_BEDROCK"},
    ),
    (
        "bedrock_aws_keys",
        "Amazon Bedrock with AWS access keys",
        [*_AWS_KEYS, _REGION],
        ["bedrock-runtime.{aws_region}.amazonaws.com"],
        {"CLAUDE_CODE_USE_BEDROCK"},
    ),
    (
        "mantle_aws_keys",
        "Amazon Bedrock Mantle with AWS access keys",
        [*_AWS_KEYS, _REGION],
        ["bedrock-mantle.{aws_region}.api.aws"],
        {"CLAUDE_CODE_USE_MANTLE"},
    ),
    (
        "anthropic_aws_api_key",
        "Claude Platform on AWS API key",
        [("ANTHROPIC_AWS_API_KEY", "workspace API key", True, True), _AWS_WORKSPACE, _REGION],
        ["aws-external-anthropic.{aws_region}.api.aws"],
        {"CLAUDE_CODE_USE_ANTHROPIC_AWS"},
    ),
    (
        "anthropic_aws_keys",
        "Claude Platform on AWS with AWS access keys",
        [*_AWS_KEYS, _AWS_WORKSPACE, _REGION],
        ["aws-external-anthropic.{aws_region}.api.aws"],
        {"CLAUDE_CODE_USE_ANTHROPIC_AWS"},
    ),
    (
        "vertex_service_account",
        "Google Cloud Agent Platform service account",
        [_SERVICE_ACCOUNT, _VERTEX_PROJECT, _VERTEX_REGION, *_MODEL_REGION_FIELDS],
        [_vertex_host(variable) for variable in ["CLOUD_ML_REGION", *_MODEL_REGIONS]],
        {"CLAUDE_CODE_USE_VERTEX"},
    ),
    (
        "google_cloud_service_account",
        "Claude Models on Google Cloud service account",
        [
            _SERVICE_ACCOUNT,
            ("ANTHROPIC_GOOGLE_CLOUD_PROJECT", "Google Cloud project ID", False, True),
            ("ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID", "workspace ID", False, True),
            ("ANTHROPIC_GOOGLE_CLOUD_LOCATION", "Google Cloud location", False, False),
        ],
        [],
        {"CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD"},
    ),
    (
        "foundry_api_key",
        "Microsoft Foundry API key",
        [("ANTHROPIC_FOUNDRY_API_KEY", "Foundry API key", True, True), _FOUNDRY_RESOURCE],
        ["{anthropic_foundry_resource}.services.ai.azure.com"],
        {"CLAUDE_CODE_USE_FOUNDRY"},
    ),
    (
        "foundry_auth_token",
        "Microsoft Foundry Entra token",
        [("ANTHROPIC_FOUNDRY_AUTH_TOKEN", "Entra token", True, True), _FOUNDRY_RESOURCE],
        ["{anthropic_foundry_resource}.services.ai.azure.com"],
        {"CLAUDE_CODE_USE_FOUNDRY"},
    ),
    (
        "bedrock_gateway",
        "Amazon Bedrock through a gateway",
        [_address("ANTHROPIC_BEDROCK_BASE_URL"), _GATEWAY_TOKEN, _OPTIONAL_REGION],
        ["{anthropic_bedrock_base_url}"],
        {"CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_SKIP_BEDROCK_AUTH"},
    ),
    (
        "mantle_gateway",
        "Amazon Bedrock Mantle through a gateway",
        [_address("ANTHROPIC_BEDROCK_MANTLE_BASE_URL"), _GATEWAY_TOKEN, _OPTIONAL_REGION],
        ["{anthropic_bedrock_mantle_base_url}"],
        {"CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_SKIP_MANTLE_AUTH"},
    ),
    (
        "anthropic_aws_gateway",
        "Claude Platform on AWS through a gateway",
        [_address("ANTHROPIC_AWS_BASE_URL"), _AWS_WORKSPACE, _GATEWAY_TOKEN],
        ["{anthropic_aws_base_url}"],
        {"CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH"},
    ),
    (
        "vertex_gateway",
        "Google Cloud Agent Platform through a gateway",
        [
            _address("ANTHROPIC_VERTEX_BASE_URL"),
            _VERTEX_PROJECT,
            _VERTEX_REGION,
            *_MODEL_REGION_FIELDS,
            _GATEWAY_TOKEN,
        ],
        ["{anthropic_vertex_base_url}"],
        {"CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_SKIP_VERTEX_AUTH"},
    ),
    (
        "google_cloud_gateway",
        "Claude Models on Google Cloud through a gateway",
        [
            _address("ANTHROPIC_GOOGLE_CLOUD_BASE_URL"),
            ("ANTHROPIC_GOOGLE_CLOUD_PROJECT", "Google Cloud project ID", False, True),
            ("ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID", "workspace ID", False, False),
            _GATEWAY_TOKEN,
        ],
        ["{anthropic_google_cloud_base_url}"],
        {"CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH"},
    ),
    (
        "foundry_gateway",
        "Microsoft Foundry through a gateway",
        [
            _address("ANTHROPIC_FOUNDRY_BASE_URL"),
            ("ANTHROPIC_FOUNDRY_API_KEY", "the gateway's key", True, False),
        ],
        ["{anthropic_foundry_base_url}"],
        {"CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH"},
    ),
]

_SECRET = {field[0] for way in _WAYS for field in way[2] if field[2]}
_LOCATING = {field[0] for way in _WAYS for field in way[2]} - _SECRET
_PLACED = {name for way in _WAYS for name in way[4]}


def _declared_spec() -> dict[str, Any]:
    return yaml.safe_load(_SPEC_FILE.read_text(encoding="utf-8"))


def test_the_ways_are_offered_in_the_choosers_order():
    assert CONNECTOR.id == "claude_code"
    assert [way.id for way in CONNECTOR.ways] == [way[0] for way in _WAYS]


@pytest.mark.parametrize(("way_id", "label", "fields", "hosts", "placed"), _WAYS, ids=[way[0] for way in _WAYS])
def test_a_way_declares_its_fields_its_hosts_and_its_placing(
    way_id: str, label: str, fields: list[Field], hosts: list[Any], placed: set[str]
):
    way = CONNECTOR.way(way_id)
    assert way is not None
    assert way.label == label
    assert way.credential.kind == "form"
    assert [(variable_of(f.key), f.label, f.secret, f.required) for f in way.credential.fields] == fields
    assert {f.target for f in way.credential.fields} <= {"env"}
    assert way.hosts == hosts
    assert WAY_PLACINGS[way_id].placed({}) == dict.fromkeys(placed, "1")


@pytest.mark.parametrize(
    ("region", "host"),
    [
        ("global", "aiplatform.googleapis.com"),
        ("us", "aiplatform.us.rep.googleapis.com"),
        ("eu", "aiplatform.eu.rep.googleapis.com"),
        ("us-east5", "us-east5-aiplatform.googleapis.com"),
    ],
)
def test_a_vertex_region_gives_its_host_and_a_models_own_region_another(region: str, host: str):
    way = CONNECTOR.way("vertex_service_account")
    assert way is not None
    assert expand_way_hosts(way.hosts, {"cloud_ml_region": region}) == [host]
    fields = {"cloud_ml_region": "asia-east1", "vertex_region_claude_haiku_4_5": region}
    assert expand_way_hosts(way.hosts, fields) == ["asia-east1-aiplatform.googleapis.com", host]


def test_a_gateway_that_takes_a_key_keeps_the_providers_authentication():
    placing = WAY_PLACINGS["foundry_gateway"]
    skipped = {"CLAUDE_CODE_USE_FOUNDRY": "1", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": "1"}
    assert placing.placed({"anthropic_foundry_api_key": ""}) == skipped
    assert placing.placed({"anthropic_foundry_api_key": "k"}) == {"CLAUDE_CODE_USE_FOUNDRY": "1"}


def test_a_gateways_token_leaves_the_other_placings_as_they_are():
    placed = WAY_PLACINGS["bedrock_gateway"].placed({"anthropic_auth_token": "t"})
    assert placed == {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1"}


def test_the_service_account_key_is_the_one_file_valued_field():
    assert {variable_of(key) for key in FILE_VALUED_KEYS} == {"GOOGLE_APPLICATION_CREDENTIALS"}


@pytest.mark.parametrize("name", sorted(_SECRET))
def test_a_credential_variable_is_refused(name: str):
    assert engine_settings_refusals({"env": {name: "v"}}) == [
        f"env.{name}: a variable that decides the model credential; a turn runs under one model credential"
    ]


@pytest.mark.parametrize("name", sorted(_LOCATING))
def test_a_locating_variable_is_refused(name: str):
    assert engine_settings_refusals({"env": {name: "v"}}) == [
        f"env.{name}: a field of the credential's way; the way carries it, never a setting"
    ]


_ADVICE = {
    "CLAUDE_CODE_USE_BEDROCK": (
        '"Amazon Bedrock API key", "Amazon Bedrock with AWS access keys", "Amazon Bedrock through a gateway"'
    ),
    "CLAUDE_CODE_USE_MANTLE": (
        '"Amazon Bedrock Mantle with AWS access keys", "Amazon Bedrock Mantle through a gateway"'
    ),
    "CLAUDE_CODE_USE_ANTHROPIC_AWS": (
        '"Claude Platform on AWS API key", "Claude Platform on AWS with AWS access keys", '
        '"Claude Platform on AWS through a gateway"'
    ),
    "CLAUDE_CODE_USE_VERTEX": (
        '"Google Cloud Agent Platform service account", "Google Cloud Agent Platform through a gateway"'
    ),
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": (
        '"Claude Models on Google Cloud service account", "Claude Models on Google Cloud through a gateway"'
    ),
    "CLAUDE_CODE_USE_FOUNDRY": (
        '"Microsoft Foundry API key", "Microsoft Foundry Entra token", "Microsoft Foundry through a gateway"'
    ),
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH": '"Amazon Bedrock through a gateway"',
    "CLAUDE_CODE_SKIP_MANTLE_AUTH": '"Amazon Bedrock Mantle through a gateway"',
    "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH": '"Claude Platform on AWS through a gateway"',
    "CLAUDE_CODE_SKIP_VERTEX_AUTH": '"Google Cloud Agent Platform through a gateway"',
    "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH": '"Claude Models on Google Cloud through a gateway"',
    "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": '"Microsoft Foundry through a gateway"',
}


@pytest.mark.parametrize("name", sorted(_PLACED))
def test_a_placed_variable_is_refused_naming_the_ways_that_place_it(name: str):
    assert engine_settings_refusals({"env": {name: "1"}}) == [
        f"env.{name}: the provider is the credential's way; connect with one of these ways instead: {_ADVICE[name]}"
    ]


@pytest.mark.parametrize("setting", ["apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh"])
def test_a_command_setting_is_refused(setting: str):
    assert setting in COMMAND_SETTINGS
    assert engine_settings_refusals({setting: "/bin/key"}) == [
        f"{setting}: {setting} is a second model credential; a turn runs under one"
    ]


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_IDENTITY_TOKEN_FILE",
        "ANTHROPIC_PROFILE",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_LOGIN_CACHE_DIRECTORY",
        "AWS_PROFILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AZURE_CLIENT_SECRET",
        "AZURE_POD_IDENTITY_AUTHORITY_HOST",
        "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
        "CLAUDE_CODE_FEDERATION_CACHE_DIR",
        "CLAUDE_CODE_HOST_CREDS_FILE",
        "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_CODE_SIMPLE",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_SESSION_INGRESS_TOKEN_FILE",
        "GCE_METADATA_HOST",
    ],
)
def test_a_credential_variable_of_no_way_is_refused(name: str):
    assert engine_settings_refusals({"env": {name: "v"}}) == [
        f"env.{name}: a variable that decides the model credential; a turn runs under one model credential"
    ]


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_FOUNDRY_NEXT",
        "ANTHROPIC_UNIX_SOCKET",
        "AWS_DEFAULT_REGION",
        "AWS_ENDPOINT_URL",
        "AWS_ENDPOINT_URL_BEDROCK_RUNTIME",
        "CLAUDE_CODE_API_BASE_URL",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
        "CLAUDE_CODE_USE_GATEWAY",
        "GOOGLE_CLOUD_PROJECT",
        "VERTEX_REGION_CLAUDE_NEXT",
    ],
)
def test_a_provider_variable_of_no_way_is_refused(name: str):
    assert engine_settings_refusals({"env": {name: "v"}}) == [
        f"env.{name}: a variable of the model's provider; the provider is the credential's way"
    ]


def test_every_refused_entry_is_named():
    refusals = engine_settings_refusals(
        {"apiKeyHelper": "/bin/key", "env": {"AWS_REGION": "us-east-1", "ANTHROPIC_API_KEY": "k"}}
    )
    assert [refusal.partition(":")[0] for refusal in refusals] == [
        "env.AWS_REGION",
        "env.ANTHROPIC_API_KEY",
        "apiKeyHelper",
    ]


@pytest.mark.parametrize("env", [None, "ANTHROPIC_API_KEY=k", ["ANTHROPIC_API_KEY=k"]])
def test_an_env_that_is_no_object_is_refused(env: Any):
    assert engine_settings_refusals({"env": env}) == ["env: must be an object of variables"]


@pytest.mark.parametrize(
    "name",
    ["ANTHROPIC_BASE_URL", "HTTPS_PROXY", "ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION", "ANTHROPIC_CUSTOM_HEADERS"],
)
def test_a_variable_that_configures_the_engine_is_a_settings_value(name: str):
    assert variable_refusal(name) is None
    assert engine_settings_refusals({"env": {name: "v"}, "modelOverrides": {}}) == []


def test_a_spec_whose_item_ships_no_connector_is_refused():
    raw = _declared_spec()
    (item,) = [item for item in raw["provides"] if item["kind"] == "agent-kind"]
    del item["connector"], item["signin_fallback_setting"]
    with pytest.raises(ValueError, match="agent kind claude_code: the plugin tai42/agents ships no connector"):
        shipped_connector(PluginSpec.model_validate(raw))


def test_a_way_without_a_placing_is_refused():
    placings = {way: placing for way, placing in WAY_PLACINGS.items() if way != "login"}
    assert declaration_refusals(CONNECTOR, placings, FILE_VALUED_KEYS) == [
        "agent kind claude_code: way login has no placing"
    ]


def test_a_placing_of_no_declared_way_is_refused():
    placings = {**WAY_PLACINGS, "other": WayPlacing()}
    assert declaration_refusals(CONNECTOR, placings, FILE_VALUED_KEYS) == [
        "agent kind claude_code: a placing names way other, which connector claude_code does not declare"
    ]


def test_a_placing_reading_a_field_of_another_way_is_refused():
    placings = {**WAY_PLACINGS, "login": WayPlacing(skip_auth="SKIP", skip_auth_without="aws_region")}
    assert declaration_refusals(CONNECTOR, placings, FILE_VALUED_KEYS) == [
        "agent kind claude_code: the placing of way login reads aws_region, no field of the way"
    ]


def test_a_file_valued_key_of_no_way_is_refused():
    assert declaration_refusals(CONNECTOR, WAY_PLACINGS, {"other_key"}) == [
        "agent kind claude_code: file-valued other_key is a field of no way"
    ]


def test_a_connector_and_placings_that_do_not_join_raise(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(connector_module, "WAY_PLACINGS", {**WAY_PLACINGS, "other": WayPlacing()})
    monkeypatch.setattr(connector_module, "FILE_VALUED_KEYS", {"other_key"})
    with pytest.raises(ValueError, match=r"a placing names way other, .*; .*file-valued other_key"):
        connector_module._joined_connector()
