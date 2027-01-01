"""Which words of a failed start reach the caller: those of a refusal typed as written for them, and no other."""

from __future__ import annotations

import importlib

import pytest
from pydantic import TypeAdapter, ValidationError
from tai42_kit.settings import NotConfiguredError

from tai42_skeleton.app.lifecycle.errors import LifecycleHandlersError, start_failure_caller_text

_REFUSALS = [
    ("tai42_kit.db", "ChecksumMismatchError"),
    ("tai42_kit.db", "DatabaseNotConfiguredError"),
    ("tai42_kit.db", "MigrationDiscoveryError"),
    ("tai42_kit.db", "SchemaOutOfDateError"),
    ("tai42_kit.settings", "NotConfiguredError"),
    ("tai42_kit.settings", "UnknownOwnedSettingError"),
    ("tai42_skeleton.access_control.errors", "AccessControlStartError"),
    ("tai42_skeleton.app.boot_rules", "ConfigInvariantError"),
    ("tai42_skeleton.app.mount_map", "MountMapError"),
    ("tai42_skeleton.app.route_registry.metadata", "CrossOwnerRouteCollisionError"),
    ("tai42_skeleton.app.route_registry.metadata", "EpochRouteAuditError"),
    ("tai42_skeleton.connectors.providers.registry", "ConnectorRegistrationError"),
    ("tai42_skeleton.exceptions.exceptions", "TaiValidationError"),
    ("tai42_skeleton.manifest.refusals", "InvalidManifestError"),
    ("tai42_skeleton.marketplace.compat", "CorePluginBootError"),
    ("tai42_skeleton.middleware.rate_limit", "RateLimitFamilyConflictError"),
    ("tai42_skeleton.operations.presets.create", "PresetSeedRefusedError"),
    ("tai42_skeleton.plugins.registry", "StudioPluginError"),
]


def _refused_value() -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        TypeAdapter(int).validate_python("s3cr3t")
    return refused.value


@pytest.mark.parametrize(("module", "name"), _REFUSALS, ids=[name for _, name in _REFUSALS])
def test_a_refusal_the_start_writes_reaches_the_caller_with_its_notes(module: str, name: str) -> None:
    refusal = getattr(importlib.import_module(module), name)("what the start refused")
    refusal.add_note("while loading the sample row")

    assert start_failure_caller_text(refusal) == "what the start refused\nwhile loading the sample row"
    assert start_failure_caller_text(LifecycleHandlersError([("sample", refusal)])) == "what the start refused"


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("store.internal:5432"),
        KeyError("sample"),
        ConnectionError("store.internal:6379"),
        _refused_value(),
    ],
    ids=lambda failure: type(failure).__name__,
)
def test_any_other_failure_gives_the_caller_no_text(failure: Exception) -> None:
    assert start_failure_caller_text(failure) is None
    assert start_failure_caller_text(LifecycleHandlersError([("sample", failure)])) is None


def test_the_handlers_failure_gives_the_text_of_the_refusal_alone() -> None:
    failed = LifecycleHandlersError(
        [("store", ConnectionError("store.internal:6379")), ("sample", NotConfiguredError("SAMPLE_URL is not set"))]
    )
    assert failed.caller_text() == "SAMPLE_URL is not set"
