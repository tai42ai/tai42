"""Tests for the additive facade seams a plugin reads without importing the
skeleton: the monitoring run-attribution model + ``attribute_run`` wrapper, the
``ResolvedConnection`` model + the three connection resolvers, and the
``sandbox_exec`` preset-mechanism accessors on ``AppPresets``."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from typing import Any, cast, get_type_hints

import pytest

from ._helpers import protocol_members

# -- Monitoring: RunAttribution + attribute_run --------------------------------


def test_run_attribution_is_a_pure_key_value_envelope():
    from tai42_contract.monitoring import RunAttribution

    empty = RunAttribution()
    assert empty.tags == []
    assert empty.metadata == {}
    # The two identity dimensions default to unset (a door that lacks either omits it).
    assert empty.user_id is None
    assert empty.session_id is None
    # No tenant/client/domain qualifier — attribution only, plus the two optional
    # backend-native identity dimensions.
    assert set(RunAttribution.model_fields) == {"tags", "metadata", "user_id", "session_id"}


class _RecordingWriter:
    """A minimal :class:`MonitoringWriter`-shaped double exercising the
    ``attribute_run`` free function over a recording ``trace_attributes``."""

    def __init__(self, trace_id: str | None):
        self._trace_id = trace_id
        self.trace_attr_calls: list[dict[str, Any]] = []
        self.entered = 0
        self.exited = 0

    def current_trace_id(self) -> str | None:
        return self._trace_id

    def trace_attributes(
        self,
        *,
        name: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> AbstractContextManager[None]:
        self.trace_attr_calls.append(
            {"name": name, "tags": tags, "metadata": metadata, "user_id": user_id, "session_id": session_id}
        )
        outer = self

        @contextmanager
        def _cm() -> Generator[None]:
            outer.entered += 1
            try:
                yield
            finally:
                outer.exited += 1

        return _cm()


def test_attribute_run_returns_the_wrapping_cm_without_entering_it():
    from tai42_contract.monitoring import RunAttribution, attribute_run
    from tai42_contract.monitoring.writer import RUN_ATTRIBUTION_TRACE_NAME, MonitoringWriter

    writer = _RecordingWriter("trace-1")
    attribution = RunAttribution(tags=["plugin_consumer"], metadata={"k": "v"}, user_id="u1", session_id="s1")
    # attribute_run is a free function composing over trace_attributes; the double
    # implements only the two methods the helper reads.
    cm = attribute_run(cast(MonitoringWriter, writer), attribution)

    # It stamps under the stable run name with the attribution tags/metadata AND the
    # two identity dimensions, and RETURNS the manager — a one-shot enter/exit here
    # would tear the scope down before any span exists, so it must NOT be entered yet.
    assert writer.trace_attr_calls == [
        {
            "name": RUN_ATTRIBUTION_TRACE_NAME,
            "tags": ["plugin_consumer"],
            "metadata": {"k": "v"},
            "user_id": "u1",
            "session_id": "s1",
        }
    ]
    assert writer.entered == 0
    assert writer.exited == 0

    with cm:
        assert writer.entered == 1
        assert writer.exited == 0
    assert writer.exited == 1


def test_attribute_run_stamps_even_before_a_trace_is_open():
    # attribute_run always attempts the stamp, even with no trace open. langfuse's
    # propagate_attributes is OTel-context-scoped, so a deposit made BEFORE the run's
    # first span is lifted onto that span's trace root when it opens INSIDE the scope
    # (a door deposits, then opens the first span). Fail-safety is trace_attributes' own.
    from tai42_contract.monitoring import RunAttribution, attribute_run
    from tai42_contract.monitoring.writer import RUN_ATTRIBUTION_TRACE_NAME, MonitoringWriter

    writer = _RecordingWriter(None)  # no active trace yet
    cm = attribute_run(cast(MonitoringWriter, writer), RunAttribution(tags=["x"], user_id="u9"))
    # The stamp is composed regardless of the (absent) trace, carrying the attribution.
    assert writer.trace_attr_calls == [
        {"name": RUN_ATTRIBUTION_TRACE_NAME, "tags": ["x"], "metadata": {}, "user_id": "u9", "session_id": None}
    ]
    with cm:
        assert writer.entered == 1
    assert writer.exited == 1


# -- Connectors: ResolvedConnection + the resolvers ----------------------------


def test_the_resolved_connection_masks_its_credential():
    from pydantic import SecretStr

    from tai42_contract.connectors import ResolvedConnection

    resolved = ResolvedConnection.model_validate(
        {
            "id": "0b6f6d0e-2f6a-4f4c-9a3c-5d1e2f3a4b5c",
            "connector_id": "acme",
            "connector_display_name": "Acme",
            "way": "signin",
            "kind": "oauth",
            "owner": "alice",
            "shared": True,
            "enabled_sub_services": ["mail"],
            "single": True,
            "created_at": "2026-01-01T00:00:00Z",
            "credential_written_at": "2026-01-01T00:00:00Z",
            "credential": {"access_token": "tok-AAAA", "fields": {"api_key": "form-BBBB"}},
        }
    )
    assert isinstance(resolved.credential.access_token, SecretStr)
    assert isinstance(resolved.credential.fields["api_key"], SecretStr)
    for secret in ("tok-AAAA", "form-BBBB"):
        assert secret not in repr(resolved)


@pytest.mark.parametrize(
    ("name", "parameters"),
    [
        ("resolve_connection", ["connector_id", "principal", "connection"]),
        ("resolve_shared_connection", ["setting", "connection_id"]),
        ("resolve_named_connection", ["connection_id", "principal"]),
    ],
)
def test_the_resolvers_answer_a_resolved_connection_over_async_io(name: str, parameters: list[str]):
    import inspect

    from tai42_contract.app import AppConnectors
    from tai42_contract.connectors import ResolvedConnection

    method = getattr(AppConnectors, name)
    assert get_type_hints(method)["return"] is ResolvedConnection
    assert list(inspect.signature(method).parameters)[1:] == parameters
    assert inspect.iscoroutinefunction(method)


@pytest.mark.parametrize(
    ("name", "parameters"),
    [("resolve_by_account", ["connector_id", "account_identity"]), ("resolve_by_id", ["connection_id"])],
)
def test_the_resolvers_with_no_principal_answer_a_refusal_or_none(name: str, parameters: list[str]):
    import inspect

    from tai42_contract.app import AppConnectors
    from tai42_contract.connectors import ConnectionRefusal, ResolvedConnection

    method = getattr(AppConnectors, name)
    assert get_type_hints(method)["return"] == ResolvedConnection | ConnectionRefusal | None
    assert list(inspect.signature(method).parameters)[1:] == parameters
    assert inspect.iscoroutinefunction(method)


# -- Presets: the four sandbox_exec preset-mechanism accessors -----------------


def test_app_presets_declares_the_four_new_accessors():
    from tai42_contract.app import AppPresets

    members = protocol_members(AppPresets)
    for name in (
        "register_input_schema_support",
        "input_schema_support",
        "register_registration_tier",
        "registration_tier",
    ):
        assert name in members, f"AppPresets is missing {name}"


def test_input_schema_support_accessor_return_type():
    from tai42_contract.app import AppPresets
    from tai42_contract.presets import PresetInputSchemaSupport

    hints = get_type_hints(AppPresets.input_schema_support)
    assert hints["return"] == PresetInputSchemaSupport | None


def test_registration_tier_reuses_the_route_action_vocabulary():
    from tai42_contract.app import RouteAction
    from tai42_contract.app.facets import AppPresets

    # The declaration takes a RouteAction (``fenced`` = admin) and the read returns
    # RouteAction | None — the SAME admin-fence vocabulary, not a new tier type.
    reg_hints = get_type_hints(AppPresets.register_registration_tier)
    assert reg_hints["tier"] == RouteAction
    read_hints = get_type_hints(AppPresets.registration_tier)
    assert read_hints["return"] == RouteAction | None


def test_app_tools_declares_the_run_time_tier_accessors():
    from tai42_contract.tools import AppTools

    members = protocol_members(AppTools)
    for name in ("register_tier", "tier"):
        assert name in members, f"AppTools is missing {name}"


def test_app_tools_declares_the_read_of_a_branchs_origin():
    from tai42_contract.tools import AppTools

    assert "base_of" in protocol_members(AppTools)
    assert get_type_hints(AppTools.base_of) == {"name": str, "return": str}


def test_tools_tier_reuses_the_route_action_vocabulary():
    from tai42_contract.app import RouteAction
    from tai42_contract.tools import AppTools

    # The tools-facet tier declaration and read use the SAME RouteAction vocabulary as the
    # presets-side name — one registry, one tier type, no second vocabulary.
    reg_hints = get_type_hints(AppTools.register_tier)
    assert reg_hints["tier"] == RouteAction
    read_hints = get_type_hints(AppTools.tier)
    assert read_hints["return"] == RouteAction | None
