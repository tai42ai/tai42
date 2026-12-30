"""The per-service REAL legs are SELECTED at manifest/variant build time.

The engine's loud-fail-at-collection is proven in ``test_real_switch.py``; these
tests prove the other half: with a seam named on ``TAI_E2E_REAL`` (and its operator
env present), the manifest builder / storage variant renders the REAL branch — the
mock stub coordinates gone, the live-vendor knobs in — and with the seam UNnamed the
render is byte-for-byte the mock default. No live creds and no booted stack: the real
leg is READY, not run (it runs only where ``TAI_E2E_REAL`` names the seam and its credentials are exported).
"""

from __future__ import annotations

import json

import pytest
from tai42_skeleton.connectors.oauth.authorization import check_redirect_issuer

from tai42_e2e import StackConfig, Topology
from tai42_e2e.child_env import origin_allowlist_env
from tai42_e2e.manifests import (
    _STRIPE_TEST_SECRET_KEY,
    ATLASSIAN_CLIENT_ID,
    CHANNEL_CONNECTOR,
    CONNECTOR_TYPE_MODULE,
    CONSENT_CONNECTOR,
    DECLARED_CONNECTOR,
    DISCOVERED_REPROBE_INTERVAL_SECONDS,
    DOCUMENT_ORIGIN,
    GITHUB_CLIENT_ID,
    GOOGLE_CLIENT_ID,
    KEYED_CONNECTOR,
    PAIR_CONNECTOR,
    SHIPPED_CONNECTOR_ISSUERS,
    SLACK_CLIENT_ID,
    STRIPE_CONNECTOR,
    _llm_env,
    build_discovered_connectors_stack,
    build_shipped_connectors_stack,
    build_stripe_stack,
    discovered_candidate_connector,
    shipped_installed_connector,
    shipped_vendor_app,
    stripe_connection_fields,
)
from tai42_e2e.marketplace import _marketplace_source_env
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.topology import InfraUnavailableError
from tai42_e2e.variants import STORAGES, resolve_variants

from ._resources_support import never_booted_resources

pytestmark = pytest.mark.needs("no-stack")


_VARIANTS = resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))


# ---- llm / embeddings seam (independent toggles) ------------------------


def test_llm_env_mock_default_is_todays_stub_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_E2E_REAL", raising=False)
    env = _llm_env(never_booted_resources(llm_base_url="http://127.0.0.1:9config/v1"))
    assert env == {
        "LLM_BASE_URL": "http://127.0.0.1:9config/v1",
        "LLM_API_KEY": "e2e-test",
        "LLM_MODEL": "gpt-4o-mini",
        "EMBEDDING_BASE_URL": "http://127.0.0.1:9config/v1",
        "EMBEDDING_API_KEY": "e2e-test",
        "EMBEDDING_MODEL": "e2e-embed",
    }


def test_llm_real_replaces_only_its_own_group(monkeypatch: pytest.MonkeyPatch) -> None:
    # llm real + embeddings mock: LLM_* points at the live provider, EMBEDDING_* still
    # at the stub (independent toggles). Default provider openai.
    monkeypatch.setenv("TAI_E2E_REAL", "llm")
    monkeypatch.delenv("REAL_E2E_LLM_PROVIDER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-xyz")
    monkeypatch.delenv("REAL_E2E_LLM_MODEL", raising=False)
    env = _llm_env(never_booted_resources(llm_base_url="http://127.0.0.1:9/v1"))
    assert env["LLM_PROVIDER_LLM"] == "openai"
    assert env["LLM_API_KEY"] == "sk-live-xyz"
    assert env["LLM_MODEL"] == "gpt-4o-mini"
    assert "LLM_BASE_URL" not in env  # no stub base on the real group
    # embeddings group untouched (still the stub)
    assert env["EMBEDDING_BASE_URL"] == "http://127.0.0.1:9/v1"
    assert env["EMBEDDING_MODEL"] == "e2e-embed"


def test_llm_real_selects_configured_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    # A non-default provider: REAL_E2E_LLM_PROVIDER picks anthropic, its own key maps to
    # LLM_API_KEY, LLM_PROVIDER_LLM carries the provider id, and the model falls back to
    # the provider default when REAL_E2E_LLM_MODEL is unset.
    monkeypatch.setenv("TAI_E2E_REAL", "llm")
    monkeypatch.setenv("REAL_E2E_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-live")
    monkeypatch.delenv("REAL_E2E_LLM_MODEL", raising=False)
    env = _llm_env(never_booted_resources(llm_base_url="http://127.0.0.1:9/v1"))
    assert env["LLM_PROVIDER_LLM"] == "anthropic"
    assert env["LLM_API_KEY"] == "sk-ant-live"
    assert env["LLM_MODEL"] == "claude-haiku-4-5-20251001"


@pytest.mark.parametrize(("configured", "model"), [("", "gpt-4o-mini"), ("gpt-4.1-nano", "gpt-4.1-nano")])
def test_llm_real_runs_the_configured_model_where_one_is_named(
    monkeypatch: pytest.MonkeyPatch, configured: str, model: str
) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", "llm")
    monkeypatch.delenv("REAL_E2E_LLM_PROVIDER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-xyz")
    monkeypatch.setenv("REAL_E2E_LLM_MODEL", configured)
    env = _llm_env(never_booted_resources(llm_base_url="http://127.0.0.1:9/v1"))
    assert env["LLM_MODEL"] == model


def test_embeddings_real_rejects_chat_only_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    # anthropic serves chat but not embeddings — selecting it for the embeddings seam
    # raises loudly (never silently falls back to a default provider).
    monkeypatch.setenv("TAI_E2E_REAL", "embeddings")
    monkeypatch.setenv("REAL_E2E_EMBEDDING_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-live")
    with pytest.raises(ValueError, match="does not serve embeddings"):
        _llm_env(never_booted_resources(llm_base_url="http://127.0.0.1:9/v1"))


def test_llm_real_unknown_provider_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", "llm")
    monkeypatch.setenv("REAL_E2E_LLM_PROVIDER", "not-a-provider")
    with pytest.raises(ValueError, match="not a known LLM provider"):
        _llm_env(never_booted_resources(llm_base_url="http://127.0.0.1:9/v1"))


@pytest.mark.parametrize("env_var", ["REAL_E2E_LLM_PROVIDER", "REAL_E2E_EMBEDDING_PROVIDER"])
@pytest.mark.parametrize("name", ["huggingface", "ollama"])
def test_a_kit_provider_the_e2e_environment_does_not_install_is_refused_naming_the_selectable_ones(
    env_var: str, name: str
) -> None:
    # The kit builds these providers, but their packages are not in the e2e environment, so the
    # real legs cannot select them; the refusal lists the providers they can select.
    from tai42_e2e.settings import real_embedding_provider, real_llm_provider

    resolve = real_llm_provider if env_var == "REAL_E2E_LLM_PROVIDER" else real_embedding_provider
    with pytest.raises(
        ValueError,
        match=rf"{env_var}={name!r} is not a known LLM provider; "
        r"valid providers: anthropic, google, mistral, openai, xai$",
    ):
        resolve({env_var: name})


# ---- classifier seam (independent toggle) -------------------------------


def test_classifier_env_mock_points_at_the_stub_root(monkeypatch: pytest.MonkeyPatch) -> None:
    # A stack that wires classifier_base_url points the classify tool at the stub's
    # root origin (the vendor appends /v1/systemone); the fixed test key rides along.
    monkeypatch.delenv("TAI_E2E_REAL", raising=False)
    env = _llm_env(
        never_booted_resources(llm_base_url="http://127.0.0.1:9/v1", classifier_base_url="http://127.0.0.1:9")
    )
    assert env["CLASSIFIER_BASE_URL"] == "http://127.0.0.1:9"
    assert env["CLASSIFIER_API_KEY"] == "e2e-test"
    assert env["CLASSIFIER_MODEL"] == "e2e-classifier"
    assert "LLM_PROVIDER_CLASSIFIER" not in env


def test_classifier_env_mock_is_inert_without_the_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    # With classifier_base_url unset the mock arm emits no CLASSIFIER_* keys (a no-op,
    # never an error) — the kit's own default provider/base applies.
    monkeypatch.delenv("TAI_E2E_REAL", raising=False)
    env = _llm_env(never_booted_resources(llm_base_url="http://127.0.0.1:9/v1"))
    assert not any(key.startswith("CLASSIFIER_") for key in env)


def test_classifier_real_selects_configured_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    # classifier real: CLASSIFIER_* points at the live provider (its own key mapped to
    # CLASSIFIER_API_KEY, LLM_PROVIDER_CLASSIFIER carries the provider id, model falls back
    # to the provider default). The llm/embeddings groups stay on the stub (independent).
    monkeypatch.setenv("TAI_E2E_REAL", "classifier")
    monkeypatch.delenv("REAL_E2E_CLASSIFIER_PROVIDER", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-live-xyz")
    monkeypatch.delenv("REAL_E2E_CLASSIFIER_MODEL", raising=False)
    env = _llm_env(
        never_booted_resources(llm_base_url="http://127.0.0.1:9/v1", classifier_base_url="http://127.0.0.1:9")
    )
    assert env["LLM_PROVIDER_CLASSIFIER"] == "typesafe"
    assert env["CLASSIFIER_API_KEY"] == "ts-live-xyz"
    assert env["CLASSIFIER_MODEL"] == "jev-latest"
    assert "CLASSIFIER_BASE_URL" not in env  # no stub base on the real group
    # llm/embeddings groups untouched (still the stub)
    assert env["LLM_BASE_URL"] == "http://127.0.0.1:9/v1"
    assert env["EMBEDDING_BASE_URL"] == "http://127.0.0.1:9/v1"


def test_classifier_real_unknown_provider_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", "classifier")
    monkeypatch.setenv("REAL_E2E_CLASSIFIER_PROVIDER", "not-a-provider")
    with pytest.raises(ValueError, match="not a known classifier provider"):
        _llm_env(never_booted_resources(classifier_base_url="http://127.0.0.1:9"))


# ---- stripe seam (env-swap manifest builder) ----------------------------


_STRIPE_TOOL_MODULES = {
    "tai42_tools_stripe.tools.create_stripe_checkout",
    "tai42_tools_stripe.tools.confirm_stripe_payment",
    "tai42_tools_stripe.tools.reconcile_stripe_payments",
    "tai42_tools_stripe.tools.create_stripe_payment_link",
}


def test_stripe_stack_installs_the_connector_its_tools_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_E2E_REAL", raising=False)
    cfg = build_stripe_stack(
        never_booted_resources(stripe_stub_base="http://127.0.0.1:9/stripe", connectors_kek="a2VrLWtleQ=="), _VARIANTS
    )
    installed = [
        (entry["item"], entry["connector"]["cardinality"], entry["connector"]["id"])
        for entry in cfg.manifest["connectors"]
    ]
    assert installed == [("confirm_stripe_payment", "one", STRIPE_CONNECTOR)]
    stripe_rows = {
        row["module"]: row.get("connector")
        for row in cfg.manifest["tools"]
        if row["module"].startswith("tai42_tools_stripe.")
    }
    assert stripe_rows == dict.fromkeys(_STRIPE_TOOL_MODULES, STRIPE_CONNECTOR)
    assert "tai42_skeleton.routers.connections" in cfg.manifest["routers_modules"]
    assert cfg.env["CONNECTORS_KEK"] == "a2VrLWtleQ=="
    assert "STRIPE_SECRET_KEY" not in cfg.env


def test_stripe_mock_default_points_at_the_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_E2E_REAL", raising=False)
    cfg = build_stripe_stack(never_booted_resources(stripe_stub_base="http://127.0.0.1:9/stripe"), _VARIANTS)
    assert cfg.env["STRIPE_API_BASE"] == "http://127.0.0.1:9/stripe"
    assert stripe_connection_fields() == {"secret_key": _STRIPE_TEST_SECRET_KEY}
    assert cfg.public_base_url_env_keys == []
    assert cfg.public_base_url is None


def test_stripe_real_drops_the_stub_and_routes_public(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", "stripe")
    monkeypatch.setenv("E2E_PUBLIC_BASE_URL", "https://e2e.example")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_live0000")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_live0000")
    cfg = build_stripe_stack(never_booted_resources(stripe_stub_base="http://127.0.0.1:9/stripe"), _VARIANTS)
    # the stub override is gone (plugin default = real api.stripe.com)
    assert "STRIPE_API_BASE" not in cfg.env
    assert "STRIPE_SECRET_KEY" not in cfg.env
    assert stripe_connection_fields() == {"secret_key": "sk_test_live0000"}
    assert cfg.env["E2E_STRIPE_WEBHOOK_SECRET"] == "whsec_live0000"
    # the callback the real webhook drives is minted on the public origin
    assert cfg.public_base_url_env_keys == ["TAI_PUBLIC_BASE_URL"]
    assert cfg.public_base_url == "https://e2e.example"


# ---- storage-s3 / storage-github real siblings --------------------------


def test_s3_real_variant_feature_env_reads_operator_coordinates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORAGE_S3_ENDPOINT", "https://ns.compat.objectstorage.example")
    monkeypatch.setenv("STORAGE_S3_BUCKET", "tai-e2e-real")
    monkeypatch.setenv("STORAGE_S3_REGION", "eu-frankfurt-1")
    monkeypatch.setenv("STORAGE_S3_ACCESS_KEY", "AKID")
    monkeypatch.setenv("STORAGE_S3_SECRET_KEY", "SECRET")
    monkeypatch.delenv("STORAGE_S3_ADDRESSING_STYLE", raising=False)
    env = STORAGES["s3-real"].feature_env(never_booted_resources())
    assert env["STORAGE_S3_ENDPOINT"] == "https://ns.compat.objectstorage.example"
    assert env["STORAGE_S3_BUCKET"] == "tai-e2e-real"
    assert env["STORAGE_S3_ADDRESSING_STYLE"] == "path"  # non-AWS default
    assert env["STORAGE_S3_REQUEST_CHECKSUM_CALCULATION"] == "when_required"


def test_s3_real_variant_loud_fails_naming_missing_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("STORAGE_S3_ENDPOINT", "STORAGE_S3_BUCKET", "STORAGE_S3_REGION", "STORAGE_S3_ACCESS_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("STORAGE_S3_SECRET_KEY", "SECRET")  # one present, the rest absent
    with pytest.raises(InfraUnavailableError) as exc:
        STORAGES["s3-real"].feature_env(never_booted_resources())
    msg = str(exc.value)
    assert "STORAGE_S3_ENDPOINT" in msg
    assert "STORAGE_S3_BUCKET" in msg
    assert "storage-s3" in msg


def test_github_real_variant_sets_only_coordinates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORAGE_GITHUB_USERNAME", "tai42-machine")
    monkeypatch.setenv("STORAGE_GITHUB_REPO", "e2e-store")
    monkeypatch.setenv("STORAGE_GITHUB_TOKEN", "github_pat_xxx")
    monkeypatch.delenv("STORAGE_GITHUB_BRANCH", raising=False)
    env = STORAGES["github-real"].feature_env(never_booted_resources())
    assert env["STORAGE_GITHUB_USERNAME"] == "tai42-machine"
    assert env["STORAGE_GITHUB_REPO"] == "e2e-store"
    assert env["STORAGE_GITHUB_TOKEN"] == "github_pat_xxx"
    # no RAW/REF/CONTENTS/TREES overrides — the plugin defaults address real GitHub
    assert not any(key.endswith(("RAW_BASE_URL", "REF_API_URL", "CONTENTS_API_URL", "TREES_API_URL")) for key in env)


# ---- marketplace runner ingest sources (independent toggles) ------------

_MP_INDEX = "http://127.0.0.1:9/pkgindex"


def test_marketplace_source_env_mock_default_is_todays_fixture_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_E2E_REAL", raising=False)
    env = _marketplace_source_env(HarnessSettings(), _MP_INDEX)
    assert env == {
        "MP_PYPI_BASE_URL": _MP_INDEX,
        "MP_GITHUB_API_BASE": f"{_MP_INDEX}/gh-api",
    }


def test_marketplace_pypi_real_drops_the_fixture_index(monkeypatch: pytest.MonkeyPatch) -> None:
    # pypi real + github mock: the PyPI override is gone (→ real pypi.org), the github
    # fixture base stays (independent toggles); no token on the pypi-only real leg.
    monkeypatch.setenv("TAI_E2E_REAL", "marketplace-pypi")
    env = _marketplace_source_env(HarnessSettings(), _MP_INDEX)
    assert "MP_PYPI_BASE_URL" not in env
    assert env["MP_GITHUB_API_BASE"] == f"{_MP_INDEX}/gh-api"
    assert "MP_GITHUB_TOKEN" not in env


def test_marketplace_github_real_drops_base_and_carries_token(monkeypatch: pytest.MonkeyPatch) -> None:
    # github real + pypi mock: the github fixture base is gone (→ real api.github.com) and
    # the operator token is carried; the PyPI fixture index stays.
    monkeypatch.setenv("TAI_E2E_REAL", "marketplace-github")
    monkeypatch.setenv("MP_GITHUB_TOKEN", "ghp_live0000")
    env = _marketplace_source_env(HarnessSettings(), _MP_INDEX)
    assert "MP_GITHUB_API_BASE" not in env
    assert env["MP_GITHUB_TOKEN"] == "ghp_live0000"
    assert env["MP_PYPI_BASE_URL"] == _MP_INDEX


# ---- connector redirect-allowlist public-origin routing -----------------


def test_connectors_mock_default_keeps_loopback_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_E2E_REAL", raising=False)
    cfg = build_shipped_connectors_stack(never_booted_resources(), _VARIANTS)
    assert shipped_vendor_app("google")[0] == GOOGLE_CLIENT_ID
    assert shipped_vendor_app("atlassian")[0] == ATLASSIAN_CLIENT_ID
    # No client rides the environment: a scenario sets each vendor app.
    assert not any(key.startswith("CONNECTORS_GOOGLE_") for key in cfg.env)
    # the allowlist key stays boot-filled from the loopback origin (no public override)
    assert cfg.origin_allowlist_env_keys == ["CONNECTORS_REDIRECT_URI_ALLOWLIST"]
    assert cfg.public_allowlist_env_keys == []
    assert cfg.public_base_url is None
    assert [entry["item"] for entry in cfg.manifest["connectors"]] == ["google", "atlassian", "slack", "github"]


def test_connectors_real_routes_allowlist_to_public_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", "connector-google")
    monkeypatch.setenv("E2E_PUBLIC_BASE_URL", "https://e2e.example")
    monkeypatch.setenv("CONNECTORS_GOOGLE_CLIENT_ID", "live-google-id")
    monkeypatch.setenv("CONNECTORS_GOOGLE_CLIENT_SECRET", "live-google-secret")
    cfg = build_shipped_connectors_stack(never_booted_resources(), _VARIANTS)
    assert shipped_vendor_app("google") == ("live-google-id", "live-google-secret")
    # atlassian still mock (independent toggle)
    assert shipped_vendor_app("atlassian")[0] == ATLASSIAN_CLIENT_ID
    # the same allowlist key now routes to the PUBLIC origin the OAuth redirect is registered at
    assert cfg.public_allowlist_env_keys == ["CONNECTORS_REDIRECT_URI_ALLOWLIST"]
    assert cfg.public_base_url == "https://e2e.example"


def test_connectors_real_slack_and_github_take_the_operator_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", "connector-slack,connector-github")
    monkeypatch.setenv("CONNECTORS_SLACK_CLIENT_ID", "live-slack-id")
    monkeypatch.setenv("CONNECTORS_SLACK_CLIENT_SECRET", "live-slack-secret")
    monkeypatch.setenv("CONNECTORS_GITHUB_CLIENT_ID", "live-github-id")
    monkeypatch.setenv("CONNECTORS_GITHUB_CLIENT_SECRET", "live-github-secret")
    assert shipped_vendor_app("slack") == ("live-slack-id", "live-slack-secret")
    assert shipped_vendor_app("github") == ("live-github-id", "live-github-secret")
    # google and atlassian keep their fixture vendor apps (independent toggles)
    assert shipped_vendor_app("google")[0] == GOOGLE_CLIENT_ID
    assert shipped_vendor_app("atlassian")[0] == ATLASSIAN_CLIENT_ID
    assert shipped_vendor_app("slack")[0] != SLACK_CLIENT_ID
    assert shipped_vendor_app("github")[0] != GITHUB_CLIENT_ID


@pytest.mark.parametrize("name", ["atlassian", "slack", "github"])
def test_the_discovered_candidate_keeps_the_shipped_connector_but_its_sign_in_endpoints(name: str) -> None:
    shipped = shipped_installed_connector(name)
    candidate = discovered_candidate_connector(name)
    (sign_in,) = [way.credential.oauth for way in candidate.connector.ways if way.credential.oauth is not None]
    assert (sign_in.endpoints, sign_in.issuer) == (None, None)
    # Everything else byte for byte: every sub-service, the item, the authorize extras.
    assert candidate.connector.sub_services == shipped.connector.sub_services
    assert candidate.item == shipped.item
    (shipped_sign_in,) = [way.credential.oauth for way in shipped.connector.ways if way.credential.oauth is not None]
    assert sign_in.extra_authorize_params == shipped_sign_in.extra_authorize_params
    assert sign_in.dead_grant_errors == shipped_sign_in.dead_grant_errors


def test_the_github_sign_in_takes_the_issuer_its_redirect_names() -> None:
    sign_in = shipped_installed_connector("github").connector.sign_in
    assert sign_in is not None
    assert sign_in.issuer is not None
    check_redirect_issuer(recorded_issuer=sign_in.issuer, iss_required=False, iss=SHIPPED_CONNECTOR_ISSUERS["github"])


def test_the_github_orgs_service_selects_the_team_tools_toolset_too() -> None:
    launch = shipped_installed_connector("github").connector.sub_services["orgs"].mcp_server
    assert launch is not None
    assert launch.extra_headers["X-MCP-Toolsets"] == "context,orgs"


def test_the_slack_connector_asks_for_every_scope_its_search_tools_need() -> None:
    (slack,) = shipped_installed_connector("slack").connector.sub_services.values()
    assert {scope for scope in slack.scopes if scope.startswith("search:")} == {
        "search:read.public",
        "search:read.private",
        "search:read.mpim",
        "search:read.im",
        "search:read.files",
        "search:read.users",
    }


@pytest.mark.parametrize("name", ["google", "atlassian", "slack", "github"])
def test_no_two_sub_services_of_a_shipped_connector_reach_one_server_alike(name: str) -> None:
    launches = [
        sub_service.mcp_server.model_dump_json() if sub_service.mcp_server is not None else sub_service.entry_point
        for sub_service in shipped_installed_connector(name).connector.sub_services.values()
    ]
    assert len(launches) == len(set(launches))


def test_the_slack_sign_in_names_its_services_words_for_a_dead_grant() -> None:
    sign_in = shipped_installed_connector("slack").connector.sign_in
    assert sign_in is not None
    assert sign_in.dead_grant_errors == ["invalid_refresh_token", "token_revoked"]


def _allowlist_cfg(*, public: bool) -> StackConfig:
    return StackConfig(
        name="c",
        topology=Topology.MULTIWORKER,
        manifest={},
        env={},
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
        public_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"] if public else [],
        public_base_url="https://e2e.example/" if public else None,
    )


def test_origin_allowlist_engine_hook_public_vs_loopback() -> None:
    # The stack-level fill: a public-listed key carries the public origin; an unlisted key
    # (the mock default) carries this stack's loopback app origins. Mirrors replica_b_origin_env.
    assert origin_allowlist_env(_allowlist_cfg(public=True), "127.0.0.1", [8001, 8002]) == {
        "CONNECTORS_REDIRECT_URI_ALLOWLIST": "https://e2e.example"
    }
    assert origin_allowlist_env(_allowlist_cfg(public=False), "127.0.0.1", [8001, 8002]) == {
        "CONNECTORS_REDIRECT_URI_ALLOWLIST": "http://127.0.0.1:8001,http://127.0.0.1:8002"
    }


def test_the_discovered_servers_profile_installs_its_items_over_the_fixture_and_signs_people_in() -> None:
    cfg = build_discovered_connectors_stack(never_booted_resources(oauth_mcp_base_url="http://127.0.0.1:9"), _VARIANTS)
    # The profile's own fixture items, installed over the fixture, and the fake channel item's
    # ``many`` connector.
    assert [entry["connector"]["id"] for entry in cfg.manifest["connectors"]] == [
        PAIR_CONNECTOR,
        CONSENT_CONNECTOR,
        DECLARED_CONNECTOR,
        KEYED_CONNECTOR,
        CHANNEL_CONNECTOR,
    ]
    servers = {
        (entry["connector"]["id"], sub_service): row["mcp_server"]["url"]
        for entry in cfg.manifest["connectors"]
        for sub_service, row in entry["connector"].get("sub_services", {}).items()
    }
    assert servers == {
        (PAIR_CONNECTOR, "first"): "http://127.0.0.1:9/mcp",
        (PAIR_CONNECTOR, "second"): "http://127.0.0.1:9/mcp",
        (CONSENT_CONNECTOR, "first"): "http://127.0.0.1:9/mcp",
        (CONSENT_CONNECTOR, "extra"): "http://127.0.0.1:9/mcp",
    }
    assert "tai42_skeleton.routers.connectors" in cfg.manifest["routers_modules"]
    assert CONNECTOR_TYPE_MODULE in cfg.manifest["lifecycle_modules"]
    assert cfg.env["ACCESS_CONTROL_ENABLE"] == "true"
    assert json.loads(cfg.env["ACCESS_CONTROL_AUTH_PROVIDERS"])[0] == "accounts-postgres"
    assert cfg.env["TAI_MCP_MCP_REPROBE_INITIAL_SECONDS"] == str(DISCOVERED_REPROBE_INTERVAL_SECONDS)
    assert cfg.env["TAI_MCP_MCP_REPROBE_MAX_SECONDS"] == str(DISCOVERED_REPROBE_INTERVAL_SECONDS)
    assert cfg.topology is Topology.REPLICAS
    assert cfg.extra_allowlist_origins == [DOCUMENT_ORIGIN]
    with pytest.raises(RuntimeError, match="OAuth MCP fixture"):
        build_discovered_connectors_stack(never_booted_resources(), _VARIANTS)
