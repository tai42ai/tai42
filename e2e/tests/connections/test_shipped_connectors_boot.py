"""The four SHIPPED connector items install, list in the directory, and start their sign-in.

The other connection legs install only the fixture items. This leg installs the four REAL shipped
items — google, atlassian, slack, github — each an ``mcp-server`` item whose connector has one
declared ``oauth`` way (read from each plugin's ``tai-plugin.yml`` at stack build), sets each
connector's vendor app through the marketplace, and asserts exactly two things:

1. The directory — ``GET /api/connections/connectors`` lists all four connectors with their
   ``oauth`` way and real sub-services.
   Each shipped recipe names no client of its own.
2. Launch-URL shape — ``POST /api/connections/start`` returns an ``authorize_url`` built PURELY
   LOCALLY from the declared authorize endpoint + the vendor app's client_id + this stack's own
   redirect origin.

Scope ENDS there. The shipped items declare the vendor authorize/token URLs, so a stub sign-in
service cannot intercept the token exchange: token, refresh and listing against live vendors is the
real-vendor leg, not exercised here.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from tai42_e2e.connections import set_vendor_app
from tai42_e2e.manifests import (
    ATLASSIAN_CLIENT_ID,
    GITHUB_CLIENT_ID,
    GOOGLE_CLIENT_ID,
    SLACK_CLIENT_ID,
    shipped_installed_connector,
    shipped_vendor_app,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:connectors", "setting:shipped-connector-items")

# The eight Google Workspace products the google connector's sub-services cover.
_GOOGLE_SUB_SERVICES = {"gmail", "calendar", "drive", "docs", "sheets", "slides", "chat", "people"}
# GitHub's per-toolset sub-services.
_GITHUB_SUB_SERVICES = {
    "repos",
    "issues",
    "pull_requests",
    "actions",
    "discussions",
    "code_security",
    "secret_protection",
    "dependabot",
    "notifications",
    "orgs",
    "users",
    "gists",
}


async def test_shipped_connectors_are_listed(shipped_connectors_stack: TaiStack) -> None:
    api = shipped_connectors_stack.api(port=shipped_connectors_stack.port_a)
    directory = await api.get("/api/connections/connectors")
    connectors = {connector["id"]: connector for connector in directory["connectors"]}

    for connector_id in ("google", "atlassian", "slack", "github"):
        assert connector_id in connectors, f"{connector_id} not listed: {sorted(connectors)}"
        connector = connectors[connector_id]
        assert connector["cardinality"] == "one", connector
        assert [(way["id"], way["kind"]) for way in connector["ways"]] == [("signin", "oauth")], connector
        # The shipped recipe names no client: its vendor app is the deployment's, set in the marketplace.
        recipe = shipped_installed_connector(connector_id).model_dump_json()
        assert "client_id_env" not in recipe, recipe
        assert "client_secret_env" not in recipe, recipe

    assert {s["id"] for s in connectors["google"]["sub_services"]} == _GOOGLE_SUB_SERVICES
    assert {s["id"] for s in connectors["atlassian"]["sub_services"]} == {"jira", "confluence", "compass"}
    assert {s["id"] for s in connectors["slack"]["sub_services"]} == {"slack"}
    assert {s["id"] for s in connectors["github"]["sub_services"]} == _GITHUB_SUB_SERVICES


async def _launch_query(stack: TaiStack, name: str, endpoint: str) -> dict[str, str]:
    """Set ``name``'s vendor app, start its sign-in and return the authorize URL's query; asserts the endpoint."""
    api = stack.api(port=stack.port_a)
    item = shipped_installed_connector(name).item
    await set_vendor_app(api, item, name, client=shipped_vendor_app(name))
    start = await api.post("/api/connections/start", json={"connector_id": name})
    authorize_url = start["authorize_url"]
    # The item's declared authorize endpoint — built locally, no vendor call.
    assert authorize_url.startswith(f"{endpoint}?"), authorize_url
    query = {key: values[0] for key, values in parse_qs(urlparse(authorize_url).query).items()}
    assert query["response_type"] == "code", query
    assert query["redirect_uri"].startswith(stack.origin(stack.port_a)), query
    assert query["code_challenge_method"] == "S256", query
    assert query["code_challenge"], query
    assert query["state"], query
    return query


# Each launch-URL assertion pins the fixture client_id; under TAI_E2E_REAL=connector-<name> the
# operator's live vendor app replaces it, so these are the mock legs — the real leg runs under TAI_E2E_REAL.
@pytest.mark.skipif(
    HarnessSettings().is_real("connector-google"),
    reason="fixture client_id is the connector-google mock leg; the real leg runs under TAI_E2E_REAL",
)
@pytest.mark.needs("setting:vendor-app", "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origin")
async def test_google_launch_url_shape(shipped_connectors_stack: TaiStack) -> None:
    query = await _launch_query(shipped_connectors_stack, "google", "https://accounts.google.com/o/oauth2/v2/auth")
    assert query["client_id"] == GOOGLE_CLIENT_ID, query
    # Every sub-service is enabled at a connect: the gmail sub-service's scopes ride the scope param.
    assert "https://www.googleapis.com/auth/gmail.readonly" in query["scope"].split(" "), query


@pytest.mark.skipif(
    HarnessSettings().is_real("connector-atlassian"),
    reason="fixture client_id is the connector-atlassian mock leg; the real leg runs under TAI_E2E_REAL",
)
@pytest.mark.needs("setting:vendor-app", "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origin")
async def test_atlassian_launch_url_shape(shipped_connectors_stack: TaiStack) -> None:
    query = await _launch_query(shipped_connectors_stack, "atlassian", "https://auth.atlassian.com/authorize")
    assert query["client_id"] == ATLASSIAN_CLIENT_ID, query
    # The way's ``extra_authorize_params`` — Atlassian 3LO requires these on authorize.
    assert query["audience"] == "api.atlassian.com", query
    assert query["prompt"] == "consent", query
    assert "read:issue:jira" in query["scope"].split(" "), query


@pytest.mark.skipif(
    HarnessSettings().is_real("connector-slack"),
    reason="fixture client_id is the connector-slack mock leg; the real leg runs under TAI_E2E_REAL",
)
@pytest.mark.needs("setting:vendor-app", "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origin")
async def test_slack_launch_url_shape(shipped_connectors_stack: TaiStack) -> None:
    query = await _launch_query(shipped_connectors_stack, "slack", "https://slack.com/oauth/v2_user/authorize")
    assert query["client_id"] == SLACK_CLIENT_ID, query
    assert "search:read" in query["scope"].split(" "), query


@pytest.mark.skipif(
    HarnessSettings().is_real("connector-github"),
    reason="fixture client_id is the connector-github mock leg; the real leg runs under TAI_E2E_REAL",
)
@pytest.mark.needs("setting:vendor-app", "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origin")
async def test_github_launch_url_shape(shipped_connectors_stack: TaiStack) -> None:
    query = await _launch_query(shipped_connectors_stack, "github", "https://github.com/login/oauth/authorize")
    assert query["client_id"] == GITHUB_CLIENT_ID, query
    assert "repo" in query["scope"].split(" "), query
