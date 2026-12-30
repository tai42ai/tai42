"""The connection stack profiles and the fixture items' connectors."""

from __future__ import annotations

import os
import sys
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    OAuthEndpoints,
    OAuthSignIn,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_contract.plugins import PluginItem, PluginSpec, connector_cardinality
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME, load_plugin_spec, parse_plugin_spec

from tai42_e2e.manifests.feature_env import _base_env, _switch
from tai42_e2e.manifests.neutral_accounts import with_accounts_sign_in
from tai42_e2e.manifests.tool_entries import (
    _CORE_ROUTERS,
    _EXTENSION_MODULES,
    _PROJECTED_API_TOOLS,
    _builtin_entries,
    _probe_tools_entry,
)
from tai42_e2e.topology import StackConfig, StackResources, Topology
from tai42_e2e_fixtures.oauth_mcp_server import DEFAULT_SCOPE, WITHHELD_SCOPE
from tai42_e2e_kinds.names import (
    EXTERNAL_CHANNEL,
    EXTERNAL_CHANNEL_MODULE,
    EXTERNAL_CONNECTOR,
    EXTERNAL_WAY_SETTING,
)

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

# The stub IdP base used when a stack allocates no IdP, and the base a shipped fixture spec
# declares its sign-in at, rendered against the stack's stub — a syntactically valid but inert
# origin (no IdP answers it), matching the value the connect flow never reaches.
FIXTURE_IDP_BASE_PLACEHOLDER = "http://127.0.0.1:0"


# The launch spec every fixture sub-service shares: spawn the managed MCP server module
# with the SUT's own interpreter (``sys.executable``, which already has
# ``tai42_e2e_fixtures``) — so the child launches with no network, no package index.
_FIXTURE_MANAGED_SERVER = McpServerDescriptor(
    type="stdio",
    command=sys.executable,
    args=["-m", "tai42_e2e_fixtures.managed_mcp_server"],
)


# The reload probe budget every stack that seeds the managed stdio server declares. The
# server is a cold Python subprocess per probe, and under load its start takes 3-8 s: past
# the platform's short reload probe budget (3 s), so a reload would record it unavailable
# and its tools would stay unbound until a later re-probe. The stack sizes the reload probe
# to the platform's cold-boot probe bound (15 s), the bound a boot probes the same child with.
MANAGED_SERVER_RELOAD_PROBE_ENV = {"TAI_MCP_MCP_RELOAD_PROBE_TIMEOUT": "15"}


def connector_keys_env(res: StackResources) -> dict[str, str]:
    """The settings that hand a stack its own connector keys, of those its resources carry."""
    keys = {"CONNECTORS_KEK": res.connectors_kek, "CONNECTORS_STATE_HMAC_KEY": res.connectors_state_hmac_key}
    return {name: key for name, key in keys.items() if key is not None}


# The fixture items and the connectors they ship or use, as the install writes them.
IDP_CONNECTOR = "e2e_idp"
NOAUTH_ALPHA_CONNECTOR = "e2e_noauth_alpha"
NOAUTH_BETA_CONNECTOR = "e2e_noauth_beta"
NOAUTH_MULTI_CONNECTOR = "e2e_noauth_multi"
WIDGETS_CONNECTOR = "e2e_widgets"
TWO_WAY_CONNECTOR = "e2e_twoway"
TOOL_CONNECTOR = "e2e_tool"
CHANNEL_CONNECTOR = "e2e_chan"
OPEN_CONNECTOR = "e2e_open"
# The tool items: one ships ``e2e_tool``; the other uses the fake channel item's ``many`` connector.
TOOL_CONNECTOR_MODULE = "tai42_e2e_fixtures.tools.connector"
CHANNEL_USER_MODULE = "tai42_e2e_fixtures.tools.channel_connection"
# The tool item that uses the connector of the fake channel item connected on its own page.
EXTERNAL_USER_MODULE = "tai42_e2e_fixtures.tools.external_connection"
# The module that registers a third custom connector type, beside the platform's two.
CONNECTOR_TYPE_MODULE = "tai42_e2e_fixtures.connector_type"
# The module that registers that type once more, without its variables.
CONNECTORS_TYPE_MODULE = "tai42_e2e_fixtures.connector_type_of_connectors"
# The vendor app the stub sign-in service knows: a scenario sets it on each OAuth fixture connector
# through the connector's vendor-app route.
FIXTURE_VENDOR_CLIENT_ID = "e2e-client"
FIXTURE_VENDOR_CLIENT_SECRET = "e2e-secret"


def _open_way(*fields: ConfigFieldSpec) -> ConnectorWay:
    """A ``form`` way of a server that needs no sign-in: its fields, if any, are optional values."""
    return ConnectorWay(id="open", label="No sign-in", credential=WayCredential(kind="form", fields=list(fields)))


def _key_way() -> ConnectorWay:
    """A ``form`` way of one secret field, placed in the managed server's env."""
    return ConnectorWay(
        id="key",
        label="API key",
        credential=WayCredential(
            kind="form", fields=[ConfigFieldSpec(key="e2e_api_key", label="API key", target="env", secret=True)]
        ),
    )


def _signin_way(idp_base: str) -> ConnectorWay:
    """The ``oauth`` way over the stub sign-in service at ``idp_base``."""
    return ConnectorWay(
        id="signin",
        label="Sign in",
        credential=WayCredential(
            kind="oauth",
            oauth=OAuthSignIn(
                endpoints=OAuthEndpoints(
                    authorize=f"{idp_base}/authorize", token=f"{idp_base}/token", revoke=f"{idp_base}/revoke"
                ),
                issuer=idp_base,
            ),
        ),
    )


def _managed(sub_id: str, display_name: str, description: str, scopes: list[str] | None = None) -> SubServiceDescriptor:
    return SubServiceDescriptor(
        id=sub_id,
        display_name=display_name,
        description=description,
        scopes=scopes or [],
        mcp_server=_FIXTURE_MANAGED_SERVER,
    )


def _installed(item: str, display_name: str, connector: ConnectorDescriptor) -> InstalledConnector:
    return InstalledConnector(item=item, plugin=item, display_name=display_name, connector=connector)


def fixture_installed_connectors(idp_base: str) -> list[InstalledConnector]:
    """The fixture items' connectors, each as its item's install records it.

    * ``e2e_idp`` — an ``mcp-server`` item whose connector has one ``oauth`` way over the stub
      sign-in service; its ``default`` sub-service launches the managed server.
    * ``e2e_noauth_alpha`` / ``e2e_noauth_beta`` — two distinct ``mcp-server`` items whose servers
      need no sign-in (a ``form`` way of no required field); ``beta``'s way carries one optional env
      value (``e2e_beta_tag``), which ``reflect_env`` reads back.
    * ``e2e_noauth_multi`` — the same with two sub-services (``alpha`` / ``beta``), each its own
      mounted server, for the sub-services act.
    * ``e2e_widgets`` — an ``mcp-server`` item with a ``form`` connector of one secret field over the
      stdio server, placed in its env.
    * ``e2e_twoway`` — an ``mcp-server`` item whose connector declares two ways: ``key`` (a ``form``
      way of one secret field) and ``signin`` (an ``oauth`` way over the stub sign-in service).
    * ``e2e_tool`` — the connector of the fake connector tool item (:data:`TOOL_CONNECTOR_MODULE`),
      a ``form`` way of one secret field its tools receive per call.
    * ``e2e_chan`` — the fake channel item's ``many`` connector, which the fake tool item
      :data:`CHANNEL_USER_MODULE` uses by ``uses_connector``.
    """
    sign_in = _signin_way(idp_base)
    return [
        _installed(
            IDP_CONNECTOR,
            "E2E Stub IdP",
            ConnectorDescriptor(
                id=IDP_CONNECTOR,
                category="dev-tools",
                ways=[sign_in],
                sub_services={"default": _managed("default", "Default", "The managed server.", ["read"])},
            ),
        ),
        _installed(
            NOAUTH_ALPHA_CONNECTOR,
            "E2E No-Auth Alpha",
            ConnectorDescriptor(
                id=NOAUTH_ALPHA_CONNECTOR,
                category="dev-tools",
                ways=[_open_way()],
                sub_services={"default": _managed("default", "Default", "The managed server.")},
            ),
        ),
        _installed(
            NOAUTH_BETA_CONNECTOR,
            "E2E No-Auth Beta",
            ConnectorDescriptor(
                id=NOAUTH_BETA_CONNECTOR,
                category="dev-tools",
                ways=[_open_way(ConfigFieldSpec(key="e2e_beta_tag", label="Beta tag", target="env", required=False))],
                sub_services={"default": _managed("default", "Default", "The managed server; reads e2e_beta_tag.")},
            ),
        ),
        _installed(
            NOAUTH_MULTI_CONNECTOR,
            "E2E No-Auth Multi",
            ConnectorDescriptor(
                id=NOAUTH_MULTI_CONNECTOR,
                category="dev-tools",
                ways=[_open_way()],
                sub_services={
                    "alpha": _managed("alpha", "Alpha", "The sub-service left enabled."),
                    "beta": _managed("beta", "Beta", "The sub-service turned off and on."),
                },
            ),
        ),
        _installed(
            WIDGETS_CONNECTOR,
            "E2E Widgets",
            ConnectorDescriptor(
                id=WIDGETS_CONNECTOR,
                category="data",
                ways=[_key_way()],
                sub_services={"default": _managed("default", "Default", "The managed server; reads e2e_api_key.")},
            ),
        ),
        _installed(
            TWO_WAY_CONNECTOR,
            "E2E Two Ways",
            ConnectorDescriptor(
                id=TWO_WAY_CONNECTOR,
                category="dev-tools",
                ways=[_key_way(), sign_in],
                sub_services={"default": _managed("default", "Default", "The managed server.", ["read"])},
            ),
        ),
        _installed(
            TOOL_CONNECTOR,
            "E2E Connector Tools",
            ConnectorDescriptor(
                id=TOOL_CONNECTOR,
                category="dev-tools",
                ways=[
                    ConnectorWay(
                        id="token",
                        label="Token",
                        credential=WayCredential(
                            kind="form",
                            fields=[ConfigFieldSpec(key="token", label="Token", target="env", secret=True)],
                        ),
                    )
                ],
            ),
        ),
        channel_installed_connector(),
    ]


def channel_installed_connector() -> InstalledConnector:
    """The fake channel item's ``many`` connector, of one ``form`` way of one secret field."""
    return _installed(
        CHANNEL_CONNECTOR,
        "E2E Stub Channel",
        ConnectorDescriptor(
            id=CHANNEL_CONNECTOR,
            category="communication",
            cardinality="many",
            ways=[
                ConnectorWay(
                    id="account",
                    label="Account",
                    credential=WayCredential(
                        kind="form",
                        fields=[ConfigFieldSpec(key="account_token", label="Token", target="env", secret=True)],
                    ),
                )
            ],
        ),
    )


def open_installed_connector() -> InstalledConnector:
    """A connector of no server whose one way asks for nothing: connecting makes it the person's to use."""
    return _installed(
        OPEN_CONNECTOR,
        "E2E Open Service",
        ConnectorDescriptor(
            id=OPEN_CONNECTOR,
            category="data",
            ways=[ConnectorWay(id="connect", label="Connect", credential=WayCredential(kind="none"))],
        ),
    )


def _installed_item(spec: PluginSpec, item: PluginItem) -> InstalledConnector:
    """The installed-connector entry of ``spec``'s item ``item``, as its install writes it."""
    if item.connector is None:
        raise RuntimeError(f"item {item.name} of plugin {spec.name} ships no connector")
    return InstalledConnector(
        item=item.name,
        plugin=spec.name,
        display_name=spec.display_name or item.name,
        description=item.description,
        connector=item.connector.model_copy(update={"cardinality": connector_cardinality(item.kind)}),
    )


def _packaged_spec(package: str) -> PluginSpec:
    """The plugin spec the installed import package ``package`` carries."""
    return parse_plugin_spec(files(package).joinpath(PLUGIN_SPEC_FILENAME).read_text(encoding="utf-8"))


def fake_item_connector(item_name: str) -> InstalledConnector:
    """The installed-connector entry of the fake plugin's item ``item_name``, read off its plugin spec."""
    spec = _packaged_spec("tai42_e2e_kinds")
    (item,) = [item for item in spec.provides if item.name == item_name]
    return _installed_item(spec, item)


# The tool row of the fake tool item using the fake channel item's connector.
CHANNEL_USER_TOOLS_ROW: dict[str, object] = {
    "title": CHANNEL_USER_MODULE,
    "module": CHANNEL_USER_MODULE,
    "connector": CHANNEL_CONNECTOR,
}


def fixture_connector_manifest(idp_base: str) -> dict[str, list[dict[str, object]]]:
    """The manifest fields the fixture items' installs write: their connectors and their tool rows."""
    return {
        "connectors": _connector_rows(fixture_installed_connectors(idp_base)),
        "tools": [
            {"title": TOOL_CONNECTOR_MODULE, "module": TOOL_CONNECTOR_MODULE, "connector": TOOL_CONNECTOR},
            CHANNEL_USER_TOOLS_ROW,
        ],
    }


def build_connections_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS, auth off — the fixture items' connections against the stub sign-in service.

    Encryption keys are random per stack; the fixture items' connectors and tool rows
    are written into the manifest as their installs write them (:func:`fixture_connector_manifest`),
    and beside them the fake channel item connected on its own page or by a form, its page's setting set,
    with the fake tool item using its connector. The notifications router serves what a connection's owner is told.
    The connectors router serves the directory and the vendor-app routes a scenario sets each OAuth
    connector's client through."""
    fixtures = fixture_connector_manifest(res.idp_base_url or FIXTURE_IDP_BASE_PLACEHOLDER)
    external = fake_item_connector(EXTERNAL_CHANNEL).model_dump(mode="json", exclude_none=True)
    manifest = {
        "default_routers": "none",
        "connectors": [*fixtures["connectors"], external],
        "channel_modules": [EXTERNAL_CHANNEL_MODULE],
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.connections",
            "tai42_skeleton.routers.connectors",
            "tai42_skeleton.routers.notifications",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "backend_module": variants.backend.module,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=True),
            *fixtures["tools"],
            {"title": EXTERNAL_USER_MODULE, "module": EXTERNAL_USER_MODULE, "connector": EXTERNAL_CONNECTOR},
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = {
        **_base_env(res, variants),
        **MANAGED_SERVER_RELOAD_PROBE_ENV,
        EXTERNAL_WAY_SETTING: "e2e-external-service",
    }
    # The connector store binds to the ``default`` database (skeleton component) _base_env
    # already declares, so it is live (store-configured); its Redis cache rides the shared
    # ``_redis_feature_env``.
    env.update(connector_keys_env(res))
    return StackConfig(
        name="connections",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=True,
        run_metrics=True,
        auth=False,
        # The OAuth connect flow signs the deployment origin and validates it against
        # CONNECTORS_REDIRECT_URI_ALLOWLIST fail-closed; the ports are known only at boot,
        # so the stack fills this with both replicas' origins.
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
    )


# The ``https`` origin the client-identity document scenario presents; the stack serves plain http,
# so the fixture fetches this origin's document from a replica with this ``Host``.
DOCUMENT_ORIGIN = "https://app.e2e.test"
# The failed-MCP re-probe cadence the profile declares: both ``TAI_MCP_MCP_REPROBE_INITIAL_SECONDS`` and
# ``TAI_MCP_MCP_REPROBE_MAX_SECONDS``, pinned at the shipped initial value so the loop's next pass is at
# most one interval away on any host while the profile's scenarios leave entries whose servers are gone.
DISCOVERED_REPROBE_INTERVAL_SECONDS = 30

# The fixture items the discovered-servers profile installs with its stack, over the profile's own
# OAuth MCP fixture (``res.oauth_mcp_base_url``).
PAIR_CONNECTOR = "e2e_pair"
CONSENT_CONNECTOR = "e2e_consent"
DECLARED_CONNECTOR = "e2e_declared"
KEYED_CONNECTOR = "e2e_keyed"


def discovered_fixture_connectors(oauth_mcp_base_url: str) -> list[InstalledConnector]:
    """The discovered-servers profile's fixture items' connectors, each as its item's install records it.

    * ``e2e_pair`` — an ``mcp-server`` item whose connector has one ``oauth`` way with its sign-in
      discovered and two sub-services (``first`` / ``second``) on the fixture's one MCP server,
      which demands a bearer: for the sub-services act.
    * ``e2e_consent`` — the same with sub-services ``first`` and ``extra``, ``extra`` asking for the
      scope the fixture never grants (:data:`WITHHELD_SCOPE`): its turn-on needs the vendor's consent.
    * ``e2e_declared`` — an ``mcp-server`` item whose connector's ``oauth`` way declares its sign-in
      (the fixture's endpoints and issuer) and serves no sub-service: the vendor app of a declared sign-in.
    * ``e2e_keyed`` — an ``mcp-server`` item whose connector has one ``form`` way and no ``oauth`` way.
    """
    server = McpServerDescriptor(type="http", url=f"{oauth_mcp_base_url}/mcp")
    discovered = ConnectorWay(id="signin", label="Sign in", credential=WayCredential(kind="oauth", oauth=OAuthSignIn()))
    declared = ConnectorWay(
        id="signin",
        label="Sign in",
        credential=WayCredential(
            kind="oauth",
            oauth=OAuthSignIn(
                endpoints=OAuthEndpoints(
                    authorize=f"{oauth_mcp_base_url}/authorize",
                    token=f"{oauth_mcp_base_url}/token",
                    revoke=f"{oauth_mcp_base_url}/revoke",
                ),
                issuer=oauth_mcp_base_url,
            ),
        ),
    )
    return [
        _installed(
            PAIR_CONNECTOR,
            "E2E Pair",
            ConnectorDescriptor(
                id=PAIR_CONNECTOR,
                category="dev-tools",
                ways=[discovered],
                sub_services={
                    sub_id: SubServiceDescriptor(id=sub_id, display_name=sub_id.title(), mcp_server=server)
                    for sub_id in ("first", "second")
                },
            ),
        ),
        _installed(
            CONSENT_CONNECTOR,
            "E2E Consent",
            ConnectorDescriptor(
                id=CONSENT_CONNECTOR,
                category="dev-tools",
                ways=[discovered],
                sub_services={
                    "first": SubServiceDescriptor(
                        id="first", display_name="First", scopes=[DEFAULT_SCOPE], mcp_server=server
                    ),
                    "extra": SubServiceDescriptor(
                        id="extra", display_name="Extra", scopes=[WITHHELD_SCOPE], mcp_server=server
                    ),
                },
            ),
        ),
        _installed(
            DECLARED_CONNECTOR,
            "E2E Declared Sign-In",
            ConnectorDescriptor(id=DECLARED_CONNECTOR, category="dev-tools", ways=[declared]),
        ),
        _installed(
            KEYED_CONNECTOR,
            "E2E Keyed",
            ConnectorDescriptor(id=KEYED_CONNECTOR, category="dev-tools", ways=[_key_way()]),
        ),
    ]


def build_discovered_connectors_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS, access control ON — connectors over the OAuth MCP fixture, installed and made by people.

    People sign in here (:func:`with_accounts_sign_in`), so a connector and a connection have an owner,
    are shared with one person or with everyone, and end with their owner's account. The connections,
    connectors and marketplace routers stand over a live store, beside the principals door, the probe
    tools and the core routers; the type :data:`CONNECTOR_TYPE_MODULE` registers is listed beside the
    platform's; and the fake channel item's ``many`` connector is installed with the fake tool item
    using it, so two principals' connections meet. The redirect allow-list carries both replicas'
    origins and :data:`DOCUMENT_ORIGIN`; the failed-MCP re-probe runs at the fixed cadence
    :data:`DISCOVERED_REPROBE_INTERVAL_SECONDS`.
    ``res.oauth_mcp_base_url`` is the profile's own OAuth MCP fixture, which the fixture items
    (:func:`discovered_fixture_connectors`) are installed over.
    """
    if res.oauth_mcp_base_url is None:
        raise RuntimeError("the discovered-servers profile needs the OAuth MCP fixture's base URL")
    manifest = {
        "default_routers": "none",
        "connectors": _connector_rows(
            [*discovered_fixture_connectors(res.oauth_mcp_base_url), channel_installed_connector()]
        ),
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.connections",
            "tai42_skeleton.routers.connectors",
            "tai42_skeleton.routers.marketplace",
            "tai42_skeleton.routers.api_keys",
            "tai42_skeleton.routers.principals",
        ],
        "lifecycle_modules": [variants.identity.lifecycle_module, CONNECTOR_TYPE_MODULE],
        "extensions_modules": _EXTENSION_MODULES,
        "backend_module": variants.backend.module,
        "storage_module": variants.storage.module,
        "tools": [_probe_tools_entry(with_backend_branches=False), CHANNEL_USER_TOOLS_ROW, *_builtin_entries()],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env["ACCESS_CONTROL_ENABLE"] = "true"
    env.update(variants.identity.auth_provider_env())
    env.update(connector_keys_env(res))
    env["TAI_MCP_MCP_REPROBE_INITIAL_SECONDS"] = str(DISCOVERED_REPROBE_INTERVAL_SECONDS)
    env["TAI_MCP_MCP_REPROBE_MAX_SECONDS"] = str(DISCOVERED_REPROBE_INTERVAL_SECONDS)
    config = StackConfig(
        name="discovered-connectors",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=False,
        run_metrics=False,
        auth=True,
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
        extra_allowlist_origins=[DOCUMENT_ORIGIN],
    )
    return with_accounts_sign_in(config)


# The shipped connector plugin dirs whose ``tai-plugin.yml`` item each stack installs.
_SHIPPED_CONNECTOR_NAMES = ("google", "atlassian", "slack", "github")


_PLUGINS_DIR = Path(__file__).resolve().parents[4] / "plugins"


# The vendor app each shipped connector is set with while its ``connector-<name>`` seam is mock.
# The client_ids are PUBLIC: the shipped-connectors leg asserts the launch URL stamps them verbatim;
# the secrets are present but unused (no token exchange happens on that leg).
GOOGLE_CLIENT_ID = "e2e-google-client-id"
ATLASSIAN_CLIENT_ID = "e2e-atlassian-client-id"
SLACK_CLIENT_ID = "e2e-slack-client-id"
GITHUB_CLIENT_ID = "e2e-github-client-id"
SHIPPED_FIXTURE_VENDOR_APPS: dict[str, tuple[str, str]] = {
    "google": (GOOGLE_CLIENT_ID, "e2e-google-client-secret"),
    "atlassian": (ATLASSIAN_CLIENT_ID, "e2e-atlassian-client-secret"),
    "slack": (SLACK_CLIENT_ID, "e2e-slack-client-secret"),
    "github": (GITHUB_CLIENT_ID, "e2e-github-client-secret"),
}


def shipped_vendor_app(name: str) -> tuple[str, str]:
    """The vendor app a scenario sets on the shipped connector ``name``: the operator's live one where its seam is real.

    Real: ``CONNECTORS_<NAME>_CLIENT_ID`` / ``_CLIENT_SECRET`` from the runner's environment, so the
    launch URL and (on the e2e host) the consent and token exchange run against the live vendor.
    """
    if _switch().is_real(f"connector-{name}"):
        prefix = f"CONNECTORS_{name.upper()}_"
        return os.environ[prefix + "CLIENT_ID"], os.environ[prefix + "CLIENT_SECRET"]
    return SHIPPED_FIXTURE_VENDOR_APPS[name]


# The authorization server each vendor's MCP server names in its protected-resource document: the
# issuer a discovered sign-in of that vendor resolves to, where its vendor app is set.
SHIPPED_CONNECTOR_ISSUERS: dict[str, str] = {
    "atlassian": "https://auth.atlassian.com/VCeDsk8ZHncYF1g234fKtc4lNipbBhu3",
    "slack": "https://mcp.slack.com",
    "github": "https://github.com/login/oauth",
}


def _connector_item(spec: PluginSpec) -> PluginItem:
    """The first item of ``spec`` that ships a connector."""
    item = next((candidate for candidate in spec.provides if candidate.connector is not None), None)
    if item is None:
        raise RuntimeError(f"plugin {spec.name} ships no connector")
    return item


def plugin_installed_connector(plugin: str) -> InstalledConnector:
    """The installed-connector entry of plugin directory ``plugin``'s connector item, as its install writes it."""
    spec = load_plugin_spec(_PLUGINS_DIR / plugin / PLUGIN_SPEC_FILENAME)
    return _installed_item(spec, _connector_item(spec))


def packaged_installed_connector(package: str) -> InstalledConnector:
    """The installed-connector entry of the connector item the installed import package ``package`` ships."""
    spec = _packaged_spec(package)
    return _installed_item(spec, _connector_item(spec))


def shipped_installed_connector(name: str) -> InstalledConnector:
    """The installed-connector entry of ``connector-<name>``'s item, as its install writes it."""
    return plugin_installed_connector(f"connector-{name}")


def discovered_candidate_connector(name: str) -> InstalledConnector:
    """``connector-<name>``'s installed connector with its ``oauth`` way's sign-in discovered.

    The way's endpoints and issuer are left out (the sign-in is found from the sub-services'
    servers); everything else is the shipped connector unchanged. Validated as an
    :class:`InstalledConnector`, so a candidate the contract refuses raises here.
    """
    shipped = shipped_installed_connector(name)
    ways = [
        way.model_copy(
            update={
                "credential": way.credential.model_copy(
                    update={"oauth": way.credential.oauth.model_copy(update={"endpoints": None, "issuer": None})}
                )
            }
        )
        if way.credential.oauth is not None
        else way
        for way in shipped.connector.ways
    ]
    candidate = shipped.model_copy(update={"connector": shipped.connector.model_copy(update={"ways": ways})})
    return InstalledConnector.model_validate(candidate.model_dump(mode="json", exclude_none=True))


def _connector_rows(entries: list[InstalledConnector]) -> list[dict[str, object]]:
    """The manifest's ``connectors`` rows of ``entries``, as their items' installs write them."""
    return [entry.model_dump(mode="json", exclude_none=True) for entry in entries]


def build_shipped_connectors_stack(res: StackResources, variants: Variants) -> StackConfig:
    """MULTIWORKER(1), no backend/metrics, auth off — the four SHIPPED connector items (google,
    atlassian, slack, github) installed in the manifest and their launch (authorize) URLs asserted.

    Mounts the connections and connectors routers over a live connector store (bound to the
    ``default`` database, so it is store-configured) with random per-stack crypto keys; a scenario
    sets each connector's vendor app (:func:`shipped_vendor_app`). The
    connect flow builds the authorize URL PURELY LOCALLY from the connector's declared authorize
    endpoint, the vendor app's client_id and this stack's own redirect origin (no network to the
    vendor), so the leg is hermetic. ``CONNECTORS_REDIRECT_URI_ALLOWLIST`` is filled at boot with
    this stack's own origin; a real connector routes it to the PUBLIC origin its OAuth redirect is
    registered at instead (``public_allowlist_env_keys``)."""
    manifest = {
        "default_routers": "none",
        "connectors": _connector_rows([shipped_installed_connector(name) for name in _SHIPPED_CONNECTOR_NAMES]),
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.connections",
            "tai42_skeleton.routers.connectors",
        ],
        "extensions_modules": _EXTENSION_MODULES,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env.update(connector_keys_env(res))
    switch = _switch()
    connectors_real = any(switch.is_real(f"connector-{name}") for name in _SHIPPED_CONNECTOR_NAMES)
    return StackConfig(
        name="shipped-connectors",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=False,
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
        public_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"] if connectors_real else [],
        public_base_url=switch.public_base_url,
    )
