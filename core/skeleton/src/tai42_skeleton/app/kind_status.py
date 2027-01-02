"""Read-only status of every pluggable kind — the introspection seam.

:func:`collect_kind_status` reports one :class:`KindStatus` row per pluggable
kind (identity, accounts, monitoring, storage, files, backend, sandbox, channels,
webhook verifiers, config, studio plugins), reading the live registries WITHOUT
mutating any of them. ``files`` reports whether the skeleton's optional file-loading
dependencies are installed, probed by locating them without importing them. Each row's
``state`` is ``active`` (a real plugin is registered), ``default`` (a built-in
fallback is serving — the NoOp monitoring recorder or the ``file`` config provider),
or ``off`` (nothing registered and the kind has no built-in fallback, or a setting the
kind needs is not configured or cannot be read — a legal, reported state, never an error).

The startup summary (:mod:`tai42_skeleton.app.lifecycle.boot`) and the
``GET /api/system/kinds`` route both render these rows, so the module lives beside
the app rather than in a router: the startup summary reports in every deployment
regardless of which routers a manifest mounts. App-bound facets are read through
the bound ``tai42_app`` handle so the summary reports the app being started and the
route reports the running app. Every read that can legally find a kind absent
returns an ``off``/``default`` row, and a provider whose settings refuse a value is
``off`` with the refusal; any other error propagates so a broken registry surfaces
loudly instead of as a silent partial table.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel, ValidationError
from pydantic_settings import SettingsError
from tai42_contract.app import tai42_app
from tai42_contract.needed_settings import NeedsSettings
from tai42_kit.access_control.registry import get_identity_provider_factory_staged
from tai42_kit.accounts.registry import iter_accounts_provider_factories_staged
from tai42_kit.db import component_binding, component_store_configured, database_password_env
from tai42_kit.model_refusals import refused_fields_text

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.config.config_mode import config_mode
from tai42_skeleton.connectors.providers.registry import list_connectors_staged
from tai42_skeleton.connectors.settings import connector_kek_configured
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.interactions.settings import interactions_store_configured
from tai42_skeleton.monitoring.noop import NoOpMonitoring
from tai42_skeleton.monitoring.registry import get_monitoring_staged
from tai42_skeleton.plugins.registry import StudioPluginError, current_registry_staged
from tai42_skeleton.publications.publishing_read import publishing_configured, publishing_setting
from tai42_skeleton.routers.tool_runs_settings import tool_runs_store_configured
from tai42_skeleton.settings.rate_limit import RateLimitSettings
from tai42_skeleton.states.db import STATES_COMPONENT, states_store_configured
from tai42_skeleton.template.files_extra import FILES_INSTALL_LINE, files_extra_installed

if TYPE_CHECKING:
    from tai42_skeleton.app.facets import StorageFacet, WebhookVerifiersFacet

# Once-per-process guard for the NoOp-monitoring warning: the startup summary
# fires it at most once even across in-place reloads (each reload re-runs the
# summary), so a monitoring-less deployment logs the warning a single time.
_NOOP_WARNED = False

# The operator-facing warning emitted once when NoOp monitoring is the active
# backend at startup-summary time — the point where "monitoring not configured"
# becomes distinguishable from "no traffic".
_NOOP_MONITORING_WARNING = (
    "monitoring: OFF — no recorder plugin installed; runs are not recorded and "
    "observability dashboards will show zeros. Install a monitoring plugin (manifest "
    "monitoring_module) to enable recording."
)

State = Literal["active", "default", "off"]


class KindStatus(BaseModel):
    """One pluggable kind's live status.

    ``plugin`` is the serving module/provider name when a real implementation is registered, else ``None``;
    ``detail`` is a short human string (provider names, channel names, or the absence reason).
    """

    kind: str
    state: State
    plugin: str | None
    detail: str


def _identity_provider_registered(name: str) -> bool:
    """Whether an identity provider is registered under ``name``.

    The registry's ``KeyError``-on-miss lookup reported as a boolean.
    """
    try:
        get_identity_provider_factory_staged(name)
    except KeyError:
        return False
    else:
        return True


def _identity_row() -> KindStatus:
    settings = access_control_settings()
    if not settings.enable:
        return KindStatus(kind="identity", state="off", plugin=None, detail="access control disabled")
    names = settings.resolved_auth_providers()
    parts = [name if _identity_provider_registered(name) else f"{name} (not registered)" for name in names]
    return KindStatus(
        kind="identity",
        state="active",
        plugin=", ".join(names),
        detail="providers: " + ", ".join(parts),
    )


def _accounts_row() -> KindStatus:
    names = [name for name, _factory in iter_accounts_provider_factories_staged()]
    if not names:
        return KindStatus(kind="accounts", state="off", plugin=None, detail="no accounts provider registered")
    return KindStatus(
        kind="accounts",
        state="active",
        plugin=", ".join(names),
        detail="providers: " + ", ".join(names),
    )


def _monitoring_row() -> KindStatus:
    # Staged read so the build-time summary + noop warning reflect the generation
    # being built (a build that adds a recorder is not reported OFF); serve-time reads
    # fall through to the committed backend.
    backend = get_monitoring_staged()
    if isinstance(backend, NoOpMonitoring):
        return KindStatus(
            kind="monitoring",
            state="default",
            plugin=None,
            detail="NoOpMonitoring — no recorder plugin installed",
        )
    cls = type(backend)
    return KindStatus(kind="monitoring", state="active", plugin=cls.__module__, detail=cls.__qualname__)


def unread_settings_text(refusal: ValidationError | SettingsError) -> str:
    """What the settings refused, without the value: a ``ValidationError``'s own text quotes it."""
    return refused_fields_text(refusal) if isinstance(refusal, ValidationError) else str(refusal)


def _provider_row(kind: str, provider: NeedsSettings | None, absent_detail: str) -> KindStatus:
    """The row of a kind one provider serves.

    ``off`` with ``absent_detail`` while none is registered, ``off`` naming the settings the provider lacks
    or the ones it cannot read, else ``active`` naming its class. The settings' refusal is this row, never an
    error of the table; each call to the provider raises it.
    """
    if provider is None:
        return KindStatus(kind=kind, state="off", plugin=None, detail=absent_detail)
    cls = type(provider)
    try:
        missing = provider.missing_settings()
    except (ValidationError, SettingsError) as exc:
        detail = f"{cls.__qualname__}: cannot read its settings: {unread_settings_text(exc)}"
        return KindStatus(kind=kind, state="off", plugin=cls.__module__, detail=detail)
    if missing:
        detail = f"{cls.__qualname__}: {', '.join(missing)} not configured"
        return KindStatus(kind=kind, state="off", plugin=cls.__module__, detail=detail)
    return KindStatus(kind=kind, state="active", plugin=cls.__module__, detail=cls.__qualname__)


def _storage_row() -> KindStatus:
    # ``provider`` rides the skeleton ``StorageFacet``, not the tai42-contract
    # ``AppStorage`` protocol, so the bound handle is read through the concrete facet.
    provider = cast("StorageFacet", tai42_app.storage).provider
    return _provider_row("storage", provider, "dead by default — no storage provider installed")


def _files_row() -> KindStatus:
    # Locating the extra's packages answers without importing the loader or any of them,
    # so a process that reports this row pays no import cost for an extra it may not use.
    if not files_extra_installed():
        return KindStatus(kind="files", state="off", plugin=None, detail=FILES_INSTALL_LINE)
    return KindStatus(kind="files", state="active", plugin=None, detail="file loading is installed (the 'files' extra)")


def _backend_row() -> KindStatus:
    backend = tai42_app.backends.backend
    if backend is None:
        return KindStatus(kind="backend", state="off", plugin=None, detail="no backend provider installed")
    cls = type(backend)
    return KindStatus(kind="backend", state="active", plugin=cls.__module__, detail=cls.__qualname__)


def _sandbox_row() -> KindStatus:
    return _provider_row("sandbox", tai42_app.sandboxes.sandbox, "no sandbox provider installed")


def _channels_row() -> KindStatus:
    names = tai42_app.channels.names()
    if not names:
        return KindStatus(kind="channels", state="off", plugin=None, detail="no channels registered")
    return KindStatus(kind="channels", state="active", plugin=None, detail="channels: " + ", ".join(names))


def _webhook_verifiers_row() -> KindStatus:
    # The registry answers for a verifier whichever manifest entry loaded its module. ``names``
    # rides the skeleton facet, not the contract ``AppWebhookVerifiers``.
    names = cast("WebhookVerifiersFacet", tai42_app.webhook_verifiers).names()
    if not names:
        return KindStatus(
            kind="webhook_verifiers",
            state="off",
            plugin=None,
            detail="no webhook verifiers registered",
        )
    return KindStatus(
        kind="webhook_verifiers",
        state="active",
        plugin=None,
        detail="verifiers: " + ", ".join(names),
    )


def _config_row() -> KindStatus:
    mode = config_mode()
    if mode == "file":
        return KindStatus(
            kind="config",
            state="default",
            plugin=None,
            detail="file — built-in default config provider",
        )
    return KindStatus(kind="config", state="active", plugin=None, detail=f"mode: {mode}")


def _studio_plugins_row() -> KindStatus:
    try:
        # Staged read so the build-time summary reflects the generation being built;
        # serve-time reads fall through to the committed registry.
        registry = current_registry_staged()
    except StudioPluginError:
        return KindStatus(
            kind="studio_plugins",
            state="off",
            plugin=None,
            detail="studio plugin registry not built",
        )
    names = sorted(registry.plugins)
    if not names:
        return KindStatus(kind="studio_plugins", state="off", plugin=None, detail="0 plugins")
    return KindStatus(
        kind="studio_plugins",
        state="active",
        plugin=None,
        detail=f"{len(names)} plugin(s): " + ", ".join(names),
    )


@dataclass(frozen=True)
class FeatureSetting:
    """One setting a gated feature needs.

    ``var`` is the env var that sets it, live-derived so it tracks a rebind of the component's
    database; it reads env only, not a store, so a doc generator calls it under a clean env to print
    the default name. ``configured`` reads the same fresh pydantic-settings the feature gates on, so
    the row tracks the live config after a reload.
    """

    var: Callable[[], str]
    configured: Callable[[], bool]


@dataclass(frozen=True)
class GatedFeature:
    """One feature gate's registration.

    The single source the live ``kinds`` table, the environment health checks, the generated
    OFF-behavior doc and the boot-time check of a plugin's required features read.

    ``kind`` is the pluggable-kind name the row reports; ``label`` is the human name
    the docs table shows; ``settings`` is every setting the feature needs, on only when
    all are configured; ``off_behavior`` is the one-line uniform-OFF contract the
    feature honors when one is not; ``off_effect`` is what a person cannot do then,
    said in the ``off`` row, ``None`` where the row names the settings alone.
    """

    kind: str
    label: str
    settings: tuple[FeatureSetting, ...]
    off_behavior: str
    off_effect: str | None = None

    def vars(self) -> list[str]:
        """Every env var the feature needs, in declaration order."""
        return [setting.var() for setting in self.settings]

    def missing(self) -> list[str]:
        """The env vars not configured, in declaration order; empty when the feature is on."""
        return [setting.var() for setting in self.settings if not setting.configured()]

    def configured(self) -> bool:
        """Whether every setting the feature needs is configured."""
        return not self.missing()


def _store_setting(component: str) -> FeatureSetting:
    """The bound database of ``component`` as a feature setting."""
    return FeatureSetting(
        var=lambda: database_password_env(component_binding(component)),
        configured=lambda: component_store_configured(component),
    )


# The feature gates: each is a kind whose ``off`` state is the honest answer
# when a setting it needs is not configured. Access control is deliberately absent: its
# off-state already surfaces through the ``identity`` row.
_GATED_FEATURES: list[GatedFeature] = [
    GatedFeature(
        kind="tool_runs",
        label="Background tool runs",
        settings=(FeatureSetting(var=lambda: "TAI_TOOL_RUNS_REDIS_URL", configured=tool_runs_store_configured),),
        off_behavior=(
            "Run reads answer 200 empty (a single run reads 404); submit refuses 501 tool-runs-not-configured."
        ),
    ),
    GatedFeature(
        kind="interactions",
        label="Interactions + notifications",
        settings=(FeatureSetting(var=lambda: "INTERACTIONS_REDIS_URL", configured=interactions_store_configured),),
        off_behavior=(
            "The notification feed and stream refuse 501 interactions-not-configured "
            "(ask refuses as a tool error); feed reads answer 200 empty."
        ),
    ),
    GatedFeature(
        kind="rate_limit",
        label="Rate limiting",
        settings=(
            FeatureSetting(
                var=lambda: "TAI_RATE_LIMIT_REDIS_URL", configured=lambda: bool(RateLimitSettings().redis.redis_url)
            ),
        ),
        off_behavior="Pass-through — every public route (registered authed=False) is unthrottled; one boot WARNING.",
    ),
    GatedFeature(
        kind="marketplace_store",
        label="Marketplace store",
        settings=(_store_setting(SKELETON_COMPONENT),),
        off_behavior=(
            "Installed and advisory reads answer 200 empty; the registry-proxy catalog is "
            "store-independent (502 against an unreachable registry); install and attribution "
            "writes refuse 501 marketplace-not-configured."
        ),
    ),
    GatedFeature(
        kind="tool_meta",
        label="Tool-metadata overlay",
        settings=(_store_setting(SKELETON_COMPONENT),),
        off_behavior="Folder and tag reads answer 200 empty; writes refuse 501 tool-meta-not-configured.",
    ),
    GatedFeature(
        kind="media_formats",
        label="Media conversions",
        settings=(_store_setting(SKELETON_COMPONENT),),
        off_behavior="The list of conversions answers 200 empty; its writes refuse 501 media-formats-not-configured.",
    ),
    GatedFeature(
        kind="connectors",
        label="Connectors store",
        settings=(
            _store_setting(SKELETON_COMPONENT),
            FeatureSetting(var=lambda: "CONNECTORS_KEK", configured=connector_kek_configured),
        ),
        off_behavior=(
            "Connector endpoints answer OFF; writes refuse 501: connectors-not-configured without the store, "
            "connectors-kek-misconfigured without the key."
        ),
        off_effect="nothing can be connected",
    ),
    GatedFeature(
        kind="versioning",
        label="Versioning",
        settings=(_store_setting(SKELETON_COMPONENT),),
        off_behavior="Preset and version reads answer 200 empty or 404; writes refuse 501 versioning-not-configured.",
    ),
    GatedFeature(
        kind="states",
        label="Subject state records",
        settings=(
            FeatureSetting(
                var=lambda: database_password_env(component_binding(STATES_COMPONENT)),
                configured=states_store_configured,
            ),
        ),
        off_behavior="Every states read and write refuses 501 states-not-configured.",
    ),
    GatedFeature(
        kind="publishing",
        label="Publishing",
        settings=(FeatureSetting(var=publishing_setting, configured=publishing_configured),),
        off_behavior=(
            "Every publishing read and write refuses 501 publishing-not-configured; the published surface answers "
            "no host."
        ),
    ),
]


def gated_features() -> dict[str, GatedFeature]:
    """Every feature gate keyed by its ``kind`` — the names a plugin's spec ``requires`` list resolves to."""
    return {feature.kind: feature for feature in _GATED_FEATURES}


def gated_feature_row(feature: GatedFeature) -> KindStatus:
    """One gated feature's live status.

    ``active`` naming its settings when all are configured, else ``off`` (a legal, reported state — never an
    error) naming the ones that are not, and what that prevents where the feature says it.
    """
    missing = feature.missing()
    if not missing:
        detail = f"{', '.join(feature.vars())} configured"
        return KindStatus(kind=feature.kind, state="active", plugin=None, detail=detail)
    detail = f"{', '.join(missing)} not configured"
    if feature.off_effect:
        detail = f"{detail}, {feature.off_effect}"
    return KindStatus(kind=feature.kind, state="off", plugin=None, detail=detail)


def _connectors_row(feature: GatedFeature) -> KindStatus:
    """The connectors feature row: the shared configured gate, with the count of registered providers appended.

    The count is shown so the table reveals how many providers are wired even when the connectors surface is off.
    """
    row = gated_feature_row(feature)
    return row.model_copy(update={"detail": f"{row.detail}, {len(list_connectors_staged())} connector(s)"})


def collect_kind_status() -> list[KindStatus]:
    """Snapshot every pluggable kind's live status, read-only.

    Eleven pluggable-kind rows (identity, accounts, monitoring, storage, files, backend,
    sandbox, channels, webhook verifiers, config, studio plugins) plus one row per gated
    feature whose ``off`` state is the honest answer when a setting it needs is not
    configured. Reads the process/app registries and the feature settings as they
    stand; each row is ``active``, ``default``, or ``off``. The ``files`` row is ``off``
    when a package of the ``files`` extra cannot be found, with the install line as its
    detail. Two documented errors become an ``off`` row: the not-built
    :class:`StudioPluginError` (the studio-plugins row) and the refusal of a value by the
    settings of the storage or the sandbox provider; every other error propagates so a
    broken registry is loud.
    """
    return [
        _identity_row(),
        _accounts_row(),
        _monitoring_row(),
        _storage_row(),
        _files_row(),
        _backend_row(),
        _sandbox_row(),
        _channels_row(),
        _webhook_verifiers_row(),
        _config_row(),
        _studio_plugins_row(),
        *(
            _connectors_row(feature) if feature.kind == "connectors" else gated_feature_row(feature)
            for feature in _GATED_FEATURES
        ),
    ]


def summary_line(row: KindStatus) -> str:
    """A row in one line, ``<state> (<plugin>) — <detail>``, the plugin only when one is named."""
    suffix = f" ({row.plugin})" if row.plugin else ""
    return f"{row.state}{suffix} — {row.detail}"


def warn_if_noop_monitoring(rows: list[KindStatus], log: logging.Logger) -> None:
    """Emit the once-per-process NoOp-monitoring warning when the monitoring row is ``default``.

    ``default`` means NoOp is the active backend. A no-op after the first warning and when a real recorder
    is installed, so a monitoring-less deployment warns exactly once across boots/reloads and a configured
    deployment never warns.
    """
    global _NOOP_WARNED
    if _NOOP_WARNED:
        return
    monitoring = next(row for row in rows if row.kind == "monitoring")
    if monitoring.state == "default":
        _NOOP_WARNED = True
        log.warning(_NOOP_MONITORING_WARNING)
