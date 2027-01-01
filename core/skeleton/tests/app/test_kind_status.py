"""``collect_kind_status`` reports the eleven pluggable kinds plus one row per
gated feature, each with the live ``active``/``default``/``off`` state of
its registry or store config, and the NoOp-monitoring warning fires once per
process only when NoOp is the active recorder."""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace

import pytest
from pydantic_settings import SettingsError
from tai42_contract.app import tai42_app
from tai42_contract.channels import SendOutcome
from tai42_contract.needed_settings import NeedsSettings

from tai42_skeleton.app import kind_status as ks
from tai42_skeleton.app.kind_status import KindStatus, collect_kind_status
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.monitoring.noop import NoOpMonitoring
from tai42_skeleton.monitoring.registry import init_monitoring, reset_monitoring
from tai42_skeleton.plugins.registry import StudioPluginError
from tai42_skeleton.template import files_extra

from .._deployment_settings import set_public_base_url, set_publish_domain
from .._fakes.addressing_channels import DeliverOnlyChannel
from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.refused_settings import RefusingSandbox, RefusingStorage, refused_value
from .._fakes.webhook_verifier import RecordingVerifier

_PLUGGABLE_KINDS = [
    "identity",
    "accounts",
    "monitoring",
    "storage",
    "files",
    "backend",
    "sandbox",
    "channels",
    "webhook_verifiers",
    "config",
    "studio_plugins",
]

# One row per gated feature, appended after the pluggable kinds.
_GATED_KINDS = [
    "tool_runs",
    "interactions",
    "rate_limit",
    "marketplace_store",
    "tool_meta",
    "media_formats",
    "connectors",
    "versioning",
    "states",
    "publishing",
]

_EXPECTED_KINDS = [*_PLUGGABLE_KINDS, *_GATED_KINDS]


class _RealMonitoring:
    """A non-NoOp monitoring backend: composes the NoOp writer/reader so it
    satisfies the ``Monitoring`` protocol without subclassing ``NoOpMonitoring``,
    so the collector reports it ``active``."""

    def __init__(self) -> None:
        self._inner = NoOpMonitoring()

    @property
    def writer(self):
        return self._inner.writer

    @property
    def reader(self):
        return self._inner.reader


class _FakeStorage(InMemoryTextStorage):
    """A registered storage provider that needs no setting."""


class _UnsetStorage(InMemoryTextStorage):
    """A registered storage provider whose settings are not set."""

    def missing_settings(self) -> tuple[str, ...]:
        return ("A_VAR", "B_VAR")


class _FakeBackend:
    """Stand-in for a registered backend provider."""


class _Channel(DeliverOnlyChannel):
    async def deliver(self, delivery) -> SendOutcome:
        return self.outcome(delivery, [])


@pytest.fixture
def bound_app(monkeypatch: pytest.MonkeyPatch, process_app_with_empty_manifest: TaiMCP):
    """The process app singleton, bound to ``tai42_app`` with an empty live manifest
    and its app-bound registries cleared, so each row is deterministic before a
    test permutes exactly one kind. Cleared again on teardown."""
    app = process_app_with_empty_manifest
    monkeypatch.setattr(app._storage_registry, "_provider", None)
    monkeypatch.setattr(app._backend_holder, "_backend", None)
    app._channel_registry.reset()
    app._webhook_verifier_registry.reset()
    reset_monitoring()
    try:
        yield app
    finally:
        app._channel_registry.reset()
        app._webhook_verifier_registry.reset()
        reset_monitoring()


def _row(kind: str) -> KindStatus:
    return next(row for row in collect_kind_status() if row.kind == kind)


def test_exact_kind_set(bound_app) -> None:
    assert [row.kind for row in collect_kind_status()] == _EXPECTED_KINDS


def test_gated_features_off_when_unconfigured(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    # With no store env, every gated feature reports ``off`` naming the env
    # vars not set — the honest introspection state, never an error.
    for var in (
        "TAI_TOOL_RUNS_REDIS_URL",
        "INTERACTIONS_REDIS_URL",
        "TAI_RATE_LIMIT_REDIS_URL",
        "TAI_DATABASE_DEFAULT_PG_PASSWORD",
        "CONNECTORS_KEK",
        "TAI_DEFAULT_REDIS_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    set_public_base_url(monkeypatch, None)
    for kind in (
        "tool_runs",
        "interactions",
        "rate_limit",
        "marketplace_store",
        "tool_meta",
        "media_formats",
        "connectors",
        "versioning",
        "states",
        "publishing",
    ):
        assert _row(kind).state == "off"


def test_gated_feature_active_when_configured(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    # A configured store flips the row to ``active`` — the row tracks the live env.
    monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")
    assert _row("tool_runs").state == "active"


@pytest.mark.parametrize(
    ("password", "key", "expected"),
    [
        (
            "pw",
            None,
            KindStatus(
                kind="connectors",
                state="off",
                plugin=None,
                detail="CONNECTORS_KEK not configured, nothing can be connected, 0 connector(s)",
            ),
        ),
        (
            None,
            "a2V5",
            KindStatus(
                kind="connectors",
                state="off",
                plugin=None,
                detail="TAI_DATABASE_DEFAULT_PG_PASSWORD not configured, nothing can be connected, 0 connector(s)",
            ),
        ),
        (
            None,
            None,
            KindStatus(
                kind="connectors",
                state="off",
                plugin=None,
                detail=(
                    "TAI_DATABASE_DEFAULT_PG_PASSWORD, CONNECTORS_KEK not configured, "
                    "nothing can be connected, 0 connector(s)"
                ),
            ),
        ),
        (
            "pw",
            "a2V5",
            KindStatus(
                kind="connectors",
                state="active",
                plugin=None,
                detail="TAI_DATABASE_DEFAULT_PG_PASSWORD, CONNECTORS_KEK configured, 0 connector(s)",
            ),
        ),
    ],
    ids=["key unset", "store unset", "both unset", "both set"],
)
def test_connectors_row_is_on_only_with_its_store_and_its_key(
    bound_app, monkeypatch: pytest.MonkeyPatch, password: str | None, key: str | None, expected: KindStatus
) -> None:
    for var, value in (("TAI_DATABASE_DEFAULT_PG_PASSWORD", password), ("CONNECTORS_KEK", key)):
        if value is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, value)
    assert _row("connectors") == expected


@pytest.mark.parametrize(
    ("base_url", "domain", "password", "state", "detail"),
    [
        (None, None, None, "off", "TAI_PUBLIC_BASE_URL not configured"),
        (None, "pages.example.net", "pw", "off", "TAI_PUBLIC_BASE_URL not configured"),
        ("http://127.0.0.1:8000", None, "pw", "off", "TAI_PUBLICATIONS_DOMAIN not configured"),
        ("https://tai.example.net", None, None, "off", "TAI_DATABASE_DEFAULT_PG_PASSWORD not configured"),
        ("http://127.0.0.1:8000", "pages.example.net", "pw", "active", "TAI_PUBLIC_BASE_URL configured"),
        ("https://tai.example.net", None, "pw", "active", "TAI_PUBLIC_BASE_URL configured"),
    ],
    ids=[
        "nothing set",
        "base URL unset",
        "domain is an address",
        "store unset",
        "domain set over an address",
        "base URL set",
    ],
)
def test_publishing_row_names_the_setting_that_turns_it_on(
    bound_app,
    monkeypatch: pytest.MonkeyPatch,
    base_url: str | None,
    domain: str | None,
    password: str | None,
    state: str,
    detail: str,
) -> None:
    set_public_base_url(monkeypatch, base_url)
    set_publish_domain(monkeypatch, domain)
    if password is None:
        monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", password)
    row = _row("publishing")
    assert (row.state, row.detail) == (state, detail)


# -- gated-feature descriptor registry -----------------------------------------


def test_registry_covers_every_gated_kind() -> None:
    # The descriptor registry the doc generator reads enumerates exactly the gated
    # kinds ``collect_kind_status`` appends — no gated kind is missing a descriptor
    # and none is stale.
    assert [feature.kind for feature in ks._GATED_FEATURES] == _GATED_KINDS


def test_every_gated_feature_has_offline_readable_metadata() -> None:
    # Each descriptor carries a non-empty human label, the env vars it needs, and a one-line
    # off-behavior contract — the offline-readable fields the doc generator renders;
    # vars() reads env only, so it resolves without booting any store.
    for feature in ks._GATED_FEATURES:
        assert feature.label.strip(), f"{feature.kind}: empty label"
        assert feature.vars(), f"{feature.kind}: no env var"
        assert all(var.strip() for var in feature.vars()), f"{feature.kind}: blank env var"
        assert feature.off_behavior.strip(), f"{feature.kind}: empty off_behavior"


# -- identity ------------------------------------------------------------------


def test_identity_active_single_registered(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    # ``redis`` is registered by the autouse identity fixture.
    monkeypatch.setattr(
        ks, "access_control_settings", lambda: SimpleNamespace(enable=True, resolved_auth_providers=lambda: ["redis"])
    )
    row = _row("identity")
    assert row.state == "active"
    assert row.plugin == "redis"
    assert row.detail == "providers: redis"


def test_identity_active_multi_flags_unregistered(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ks,
        "access_control_settings",
        lambda: SimpleNamespace(enable=True, resolved_auth_providers=lambda: ["redis", "ghost"]),
    )
    row = _row("identity")
    assert row.state == "active"
    assert row.plugin == "redis, ghost"
    assert row.detail == "providers: redis, ghost (not registered)"


def test_identity_off_when_access_control_disabled(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ks, "access_control_settings", lambda: SimpleNamespace(enable=False, resolved_auth_providers=lambda: ["redis"])
    )
    row = _row("identity")
    assert row.state == "off"
    assert row.plugin is None
    assert row.detail == "access control disabled"


# -- accounts ------------------------------------------------------------------


def test_accounts_off_when_registry_empty(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ks, "iter_accounts_provider_factories_staged", list)
    row = _row("accounts")
    assert row.state == "off"
    assert row.plugin is None
    assert row.detail == "no accounts provider registered"


def test_accounts_active_when_registered(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ks, "iter_accounts_provider_factories_staged", lambda: [("email", object), ("phone", object)])
    row = _row("accounts")
    assert row.state == "active"
    assert row.plugin == "email, phone"
    assert row.detail == "providers: email, phone"


# -- monitoring ----------------------------------------------------------------


def test_monitoring_default_when_noop(bound_app) -> None:
    reset_monitoring()
    row = _row("monitoring")
    assert row.state == "default"
    assert row.plugin is None
    assert row.detail == "NoOpMonitoring — no recorder plugin installed"


def test_monitoring_active_when_backend_registered(bound_app) -> None:
    init_monitoring(_RealMonitoring())
    row = _row("monitoring")
    assert row.state == "active"
    assert row.plugin == _RealMonitoring.__module__
    assert row.detail == "_RealMonitoring"


# -- storage -------------------------------------------------------------------


def test_storage_off_when_no_provider(bound_app) -> None:
    row = _row("storage")
    assert row.state == "off"
    assert row.plugin is None
    assert row.detail == "dead by default — no storage provider installed"


def test_storage_active_when_provider_registered(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bound_app._storage_registry, "_provider", _FakeStorage())
    row = _row("storage")
    assert row.state == "active"
    assert row.plugin == _FakeStorage.__module__
    assert row.detail == "_FakeStorage"


def test_storage_off_when_a_setting_is_missing(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bound_app._storage_registry, "_provider", _UnsetStorage())
    assert _row("storage") == KindStatus(
        kind="storage",
        state="off",
        plugin=_UnsetStorage.__module__,
        detail="_UnsetStorage: A_VAR, B_VAR not configured",
    )


_REFUSALS = [
    pytest.param(refused_value(), "create_dirs: bool_parsing", id="a value the group refuses"),
    pytest.param(
        SettingsError('error parsing value for field "a"'), 'error parsing value for field "a"', id="undecoded"
    ),
]


@pytest.mark.parametrize(("refusal", "words"), _REFUSALS)
def test_storage_off_when_its_settings_refuse_a_value(
    bound_app, monkeypatch: pytest.MonkeyPatch, refusal: Exception, words: str
) -> None:
    monkeypatch.setattr(bound_app._storage_registry, "_provider", RefusingStorage(refusal))
    assert _row("storage") == KindStatus(
        kind="storage",
        state="off",
        plugin=RefusingStorage.__module__,
        detail=f"RefusingStorage: cannot read its settings: {words}",
    )


def test_any_other_error_of_a_provider_s_settings_propagates(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bound_app._storage_registry, "_provider", RefusingStorage(RuntimeError("broken")))
    with pytest.raises(RuntimeError, match="broken"):
        collect_kind_status()


# -- backend -------------------------------------------------------------------


def test_backend_off_when_empty(bound_app) -> None:
    row = _row("backend")
    assert row.state == "off"
    assert row.detail == "no backend provider installed"


def test_backend_active_when_registered(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bound_app._backend_holder, "_backend", _FakeBackend())
    row = _row("backend")
    assert row.state == "active"
    assert row.plugin == _FakeBackend.__module__
    assert row.detail == "_FakeBackend"


# -- sandbox -------------------------------------------------------------------


class _FakeSandbox(NeedsSettings):
    """Stand-in for a registered sandbox provider that needs no setting (kind-status reads its type and what it
    lacks)."""


class _UnsetSandbox(NeedsSettings):
    """Stand-in for a registered sandbox provider whose settings are not set."""

    def missing_settings(self) -> tuple[str, ...]:
        return ("A_VAR", "B_VAR")


def test_sandbox_off_when_empty(bound_app) -> None:
    row = _row("sandbox")
    assert row.state == "off"
    assert row.detail == "no sandbox provider installed"


def test_sandbox_active_when_registered(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", _FakeSandbox())
    row = _row("sandbox")
    assert row.state == "active"
    assert row.plugin == _FakeSandbox.__module__
    assert row.detail == "_FakeSandbox"


def test_sandbox_off_when_a_setting_is_missing(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", _UnsetSandbox())
    assert _row("sandbox") == KindStatus(
        kind="sandbox",
        state="off",
        plugin=_UnsetSandbox.__module__,
        detail="_UnsetSandbox: A_VAR, B_VAR not configured",
    )


@pytest.mark.parametrize(("refusal", "words"), _REFUSALS)
def test_sandbox_off_when_its_settings_refuse_a_value(
    bound_app, monkeypatch: pytest.MonkeyPatch, refusal: Exception, words: str
) -> None:
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", RefusingSandbox(refusal))
    assert _row("sandbox") == KindStatus(
        kind="sandbox",
        state="off",
        plugin=RefusingSandbox.__module__,
        detail=f"RefusingSandbox: cannot read its settings: {words}",
    )


# -- channels ------------------------------------------------------------------


def test_channels_off_when_none_registered(bound_app) -> None:
    row = _row("channels")
    assert row.state == "off"
    assert row.detail == "no channels registered"


def test_channels_active_lists_sorted_names(bound_app) -> None:
    tai42_app.channels.register("zeta", _Channel())
    tai42_app.channels.register("alpha", _Channel())
    row = _row("channels")
    assert row.state == "active"
    assert row.plugin is None
    assert row.detail == "channels: alpha, zeta"


# -- webhook verifiers ---------------------------------------------------------


def test_webhook_verifiers_off_when_none_configured(bound_app) -> None:
    row = _row("webhook_verifiers")
    assert row.state == "off"
    assert row.detail == "no webhook verifiers registered"


def test_webhook_verifiers_active_names_a_verifier_a_lifecycle_module_registered(
    bound_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = Manifest.model_validate({"lifecycle_modules": ["pkg.verifiers"]})
    monkeypatch.setattr(bound_app, "_manifest", manifest)
    bound_app.webhook_verifiers.register("signed", RecordingVerifier())
    row = _row("webhook_verifiers")
    assert row.state == "active"
    assert row.detail == "verifiers: signed"


def test_webhook_verifiers_off_when_a_named_module_registers_none(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = Manifest.model_validate({"webhook_verifier_modules": ["pkg.a"]})
    monkeypatch.setattr(bound_app, "_manifest", manifest)
    assert _row("webhook_verifiers").state == "off"


# -- config --------------------------------------------------------------------


def test_config_default_for_file_mode(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ks, "config_mode", lambda: "file")
    row = _row("config")
    assert row.state == "default"
    assert row.detail == "file — built-in default config provider"


def test_config_active_for_non_file_mode(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ks, "config_mode", lambda: "external")
    row = _row("config")
    assert row.state == "active"
    assert row.detail == "mode: external"


# -- studio plugins ------------------------------------------------------------


def test_studio_plugins_off_when_registry_not_built(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise() -> None:
        raise StudioPluginError("not built")

    monkeypatch.setattr(ks, "current_registry_staged", _raise)
    row = _row("studio_plugins")
    assert row.state == "off"
    assert row.detail == "studio plugin registry not built"


def test_studio_plugins_off_when_built_but_empty(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ks, "current_registry_staged", lambda: SimpleNamespace(plugins={}))
    row = _row("studio_plugins")
    assert row.state == "off"
    assert row.detail == "0 plugins"


def test_studio_plugins_active_lists_sorted_names(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ks, "current_registry_staged", lambda: SimpleNamespace(plugins={"zeta": 1, "alpha": 2}))
    row = _row("studio_plugins")
    assert row.state == "active"
    assert row.detail == "2 plugin(s): alpha, zeta"


# -- once-per-process NoOp warning ---------------------------------------------


def test_noop_warning_fires_once_across_calls(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    monkeypatch.setattr(ks, "_NOOP_WARNED", False)
    rows = [KindStatus(kind="monitoring", state="default", plugin=None, detail="noop")]
    log = logging.getLogger("test.kind_status")
    with caplog.at_level(logging.WARNING, logger="test.kind_status"):
        ks.warn_if_noop_monitoring(rows, log)
        ks.warn_if_noop_monitoring(rows, log)
    warnings = [r for r in caplog.records if "monitoring: OFF" in r.getMessage()]
    assert len(warnings) == 1


def test_noop_warning_silent_when_backend_active(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    monkeypatch.setattr(ks, "_NOOP_WARNED", False)
    rows = [KindStatus(kind="monitoring", state="active", plugin="pkg", detail="Real")]
    log = logging.getLogger("test.kind_status")
    with caplog.at_level(logging.WARNING, logger="test.kind_status"):
        ks.warn_if_noop_monitoring(rows, log)
    warnings = [r for r in caplog.records if "monitoring: OFF" in r.getMessage()]
    assert warnings == []


# -- the files row ------------------------------------------------------------------

_FILES_INSTALL_LINE = (
    "tai42-skeleton 'files' resource loading requires the 'files' optional "
    "dependencies (magika, pandas, langchain-community, pypdf, docx2txt, "
    "openpyxl, tabulate, beautifulsoup4, python-pptx, striprtf, odfpy, "
    "ebooklib). Install them with: pip install 'tai42-skeleton[files]'"
)


@pytest.mark.usefixtures("files_extra_missing")
def test_files_off_names_the_install_line_and_probes_again(bound_app) -> None:
    expected = KindStatus(kind="files", state="off", plugin=None, detail=_FILES_INSTALL_LINE)
    assert _row("files") == expected
    assert _row("files") == expected


def test_files_active_when_the_extra_is_installed(bound_app) -> None:
    assert _row("files") == KindStatus(
        kind="files", state="active", plugin=None, detail="file loading is installed (the 'files' extra)"
    )


def test_the_files_row_imports_neither_the_loader_nor_the_extra(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("tai42_skeleton.template.file_loading", "magika", "pandas"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    assert _row("files").state == "active"
    assert "tai42_skeleton.template.file_loading" not in sys.modules
    assert "magika" not in sys.modules
    assert "pandas" not in sys.modules


def test_a_failing_files_probe_fails_the_summary(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    def _find_spec(name: str, package: str | None = None):
        raise ValueError(f"{name}.__spec__ is None")

    monkeypatch.setattr(files_extra, "find_spec", _find_spec)
    with pytest.raises(ValueError, match="__spec__ is None"):
        collect_kind_status()
