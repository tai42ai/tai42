"""The stable ``ErrorKind`` taxonomy and its :func:`error_kind` resolver.

Covers the closed-set compatibility snapshot, the per-exception stamp table over
EVERY stamped contract error, the fallback registry's MRO walk, the bounded
``__cause__`` recursion, the instance-beats-class rule, and the rename-immunity
pin — the exact fragility (matching an error by its class NAME or message text)
this feature removes.
"""

from __future__ import annotations

import pytest

from tai42_contract.channels import ChannelDeliveryError, ChannelInputError
from tai42_contract.connectors.errors import (
    ConnectionRefusedByResolverError,
    ConnectionSealMismatchError,
    ConnectorClientRequiredError,
    ConnectorError,
    ConnectorOutOfReachError,
    MalformedConnectionIdError,
)
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.store import ConnectionAccountTakenError, ConnectionSlot, ConnectionSlotTakenError
from tai42_contract.conversations import (
    CrossTargetMergeError,
    MultichannelDisabledError,
    NotLinkedError,
    PairCodeInvalidError,
)
from tai42_contract.errors import (
    ERROR_KIND_ATTR,
    CallerFacingError,
    ClientConnectError,
    ClientDisconnectedError,
    ClientRequestNotRunError,
    CompletionOwedError,
    ErrorKind,
    FailedCallResultError,
    error_kind,
    own_error_kind,
    register_error_kind,
)
from tai42_contract.interactions.models.media_errors import (
    MediaError,
    MediaNotFoundError,
    MediaSourceReadError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
    MediaTypeNotAllowedError,
)
from tai42_contract.monitoring.errors import (
    MonitoringError,
    MonitoringReadNotServedError,
    MonitoringReadNotSupportedError,
    TraceNotFoundError,
)
from tai42_contract.presets.errors import (
    PresetError,
    PresetExistsError,
    PresetNameConflictError,
    PresetNotFoundError,
    PresetVersionNotFoundError,
)
from tai42_contract.sandbox.errors import (
    SandboxCreateTakenOverError,
    SandboxDurabilityChangeError,
    SandboxEnvironmentNotReadyError,
    SandboxEphemeralSleepError,
    SandboxError,
    SandboxExecTimeoutError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSessionBeingCreatedError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxSessionNotRunningError,
    SandboxSpecRejectedError,
    SandboxTarMemberOutsideWorkspaceError,
    SandboxUnavailableError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldBySessionError,
    SandboxWorkspaceHeldError,
)
from tai42_contract.settings_profiles.errors import (
    SettingsProfileError,
    SettingsProfileExistsError,
    SettingsProfileNotFoundError,
    SettingsProfileVersionNotFoundError,
)
from tai42_contract.tool_meta.errors import (
    FolderCycleError,
    FolderNameConflictError,
    FolderNotEmptyError,
    FolderNotFoundError,
    ToolMetaError,
)
from tai42_contract.versioning.errors import (
    DocumentExistsError,
    DocumentNotFoundError,
    DocumentStoreError,
    DocumentVersionNotFoundError,
)
from tai42_contract.webhooks import WebhookVerificationError

# -- Closed-set compatibility snapshot -----------------------------------------


def test_error_kind_is_the_closed_promised_set():
    # This exact value set is the compatibility promise: a value is never renamed
    # or removed, and a NEW value here is a deliberate minor bump — so this snapshot
    # is the wall a rename/removal breaks against.
    assert {k.value for k in ErrorKind} == {
        "delivery_failed",
        "timed_out",
        "bad_input",
        "unauthorized",
        "not_found",
        "conflict",
        "unavailable",
        "upstream_error",
        "cancelled",
        "completion_owed",
        "unknown",
    }


def test_error_kind_values_equal_their_strings():
    # StrEnum: a member IS its wire string, so a persisted/transported value round-trips.
    assert ErrorKind.NOT_FOUND == "not_found"
    assert ErrorKind("not_found") is ErrorKind.NOT_FOUND


# -- The full stamp table over every stamped contract exception ----------------

_STAMPED_CONTRACT_ERRORS: list[tuple[BaseException, ErrorKind]] = [
    # channels
    (ChannelDeliveryError("boom"), ErrorKind.DELIVERY_FAILED),
    (ChannelInputError("boom"), ErrorKind.BAD_INPUT),
    # shared client errors
    (ClientDisconnectedError(), ErrorKind.UNAVAILABLE),
    (ClientConnectError(), ErrorKind.UNAVAILABLE),
    (ClientRequestNotRunError(), ErrorKind.UNAVAILABLE),
    # an act that landed, its completion owed
    (CompletionOwedError("landed", "owed", ValueError("x")), ErrorKind.COMPLETION_OWED),
    # sandbox family
    (SandboxError("x"), ErrorKind.UPSTREAM_ERROR),
    (SandboxUnavailableError("x"), ErrorKind.UNAVAILABLE),
    (SandboxSessionNotFoundError("sid"), ErrorKind.NOT_FOUND),
    (SandboxFileNotFoundError("/w/a.txt"), ErrorKind.NOT_FOUND),
    (SandboxExecTimeoutError(timeout_seconds=1.0, stdout_len=0, stderr_len=0), ErrorKind.TIMED_OUT),
    (SandboxSpecRejectedError("x"), ErrorKind.BAD_INPUT),
    (SandboxRefusedError("x"), ErrorKind.CONFLICT),
    (SandboxSessionHasNoTtlError("s"), ErrorKind.CONFLICT),
    (SandboxWorkspaceHeldError("k"), ErrorKind.CONFLICT),
    (SandboxWorkspaceHeldBySessionError("k", "s"), ErrorKind.CONFLICT),
    (SandboxDurabilityChangeError("k"), ErrorKind.BAD_INPUT),
    (SandboxSessionBeingCreatedError("k"), ErrorKind.CONFLICT),
    (SandboxEphemeralSleepError("s"), ErrorKind.CONFLICT),
    (SandboxEnvironmentNotReadyError("sha256:ab"), ErrorKind.CONFLICT),
    (SandboxCreateTakenOverError("k"), ErrorKind.UPSTREAM_ERROR),
    (SandboxVerbNotSupportedError("v", "P"), ErrorKind.UNAVAILABLE),
    (SandboxPathOutsideWorkspaceError("..", "/workspace"), ErrorKind.BAD_INPUT),
    (SandboxTarMemberOutsideWorkspaceError("../x"), ErrorKind.BAD_INPUT),
    (SandboxNotADirectoryError("a.txt"), ErrorKind.CONFLICT),
    (SandboxSessionNotRunningError("s", "asleep"), ErrorKind.CONFLICT),
    (SandboxPlatformPathError(".tai42-session"), ErrorKind.BAD_INPUT),
    (SandboxIsADirectoryError("skills"), ErrorKind.BAD_INPUT),
    (SandboxPutFileBoundError(2, 1), ErrorKind.BAD_INPUT),
    (SandboxNotATarStreamError("truncated header"), ErrorKind.BAD_INPUT),
    # versioned-document store
    (DocumentStoreError("k", "n", "m"), ErrorKind.UPSTREAM_ERROR),
    (DocumentExistsError("k", "n"), ErrorKind.CONFLICT),
    (DocumentNotFoundError("k", "n"), ErrorKind.NOT_FOUND),
    (DocumentVersionNotFoundError("k", "n", 2), ErrorKind.NOT_FOUND),
    # presets view
    (PresetError("n", "m"), ErrorKind.UPSTREAM_ERROR),
    (PresetNotFoundError("n"), ErrorKind.NOT_FOUND),
    (PresetExistsError("n"), ErrorKind.CONFLICT),
    (PresetVersionNotFoundError("n"), ErrorKind.NOT_FOUND),
    (PresetNameConflictError("n"), ErrorKind.CONFLICT),
    # settings-profiles view
    (SettingsProfileError("n", "m"), ErrorKind.UPSTREAM_ERROR),
    (SettingsProfileNotFoundError("n"), ErrorKind.NOT_FOUND),
    (SettingsProfileExistsError("n"), ErrorKind.CONFLICT),
    (SettingsProfileVersionNotFoundError("n"), ErrorKind.NOT_FOUND),
    # tool-metadata store
    (ToolMetaError("m"), ErrorKind.UPSTREAM_ERROR),
    (FolderNotFoundError("fid"), ErrorKind.NOT_FOUND),
    (FolderNotEmptyError("fid"), ErrorKind.CONFLICT),
    (FolderCycleError("fid"), ErrorKind.CONFLICT),
    (FolderNameConflictError("n", None), ErrorKind.CONFLICT),
    # monitoring
    (MonitoringError("m"), ErrorKind.UPSTREAM_ERROR),
    (TraceNotFoundError("m"), ErrorKind.NOT_FOUND),
    (MonitoringReadNotSupportedError("m"), ErrorKind.UNAVAILABLE),
    (MonitoringReadNotServedError("m"), ErrorKind.BAD_INPUT),
    # connectors family
    (ConnectorError("c"), ErrorKind.UPSTREAM_ERROR),
    (ConnectorClientRequiredError("acme", issuer="https://auth.example.invalid", who="alice"), ErrorKind.UNAVAILABLE),
    (ConnectionRefusedByResolverError("connector acme is not installed"), ErrorKind.BAD_INPUT),
    (ConnectionSlotTakenError(ConnectionSlot("acme", "alice", "private")), ErrorKind.CONFLICT),
    (ConnectionAccountTakenError("acct-1"), ErrorKind.CONFLICT),
    (ConnectionSealMismatchError("c1"), ErrorKind.UPSTREAM_ERROR),
    (ConnectorOutOfReachError("acme"), ErrorKind.NOT_FOUND),
    (MalformedConnectionIdError("bad-id"), ErrorKind.NOT_FOUND),
    # conversations pairing family
    (PairCodeInvalidError("nope"), ErrorKind.BAD_INPUT),
    (NotLinkedError("solo"), ErrorKind.CONFLICT),
    (MultichannelDisabledError("off"), ErrorKind.UNAVAILABLE),
    (CrossTargetMergeError("cross"), ErrorKind.BAD_INPUT),
    # connectors service protocol
    (ConnectionConflictError("taken"), ErrorKind.CONFLICT),
    # webhooks
    (WebhookVerificationError("sig"), ErrorKind.UNAUTHORIZED),
    # served-media seam family (ingest, bind, read)
    (MediaError("x"), ErrorKind.UPSTREAM_ERROR),
    (MediaTooLargeError("x"), ErrorKind.BAD_INPUT),
    (MediaTypeNotAllowedError("x"), ErrorKind.BAD_INPUT),
    (MediaStoreUnavailableError("x"), ErrorKind.UNAVAILABLE),
    (MediaSourceReadError("x"), ErrorKind.UPSTREAM_ERROR),
    (MediaNotFoundError("x"), ErrorKind.NOT_FOUND),
]


@pytest.mark.parametrize(
    ("exc", "expected"),
    _STAMPED_CONTRACT_ERRORS,
    ids=lambda v: v if isinstance(v, ErrorKind) else type(v).__name__,
)
def test_stamped_contract_exception_resolves_to_its_kind(exc: BaseException, expected: ErrorKind):
    assert error_kind(exc) is expected


def test_every_stamped_class_carries_the_well_known_attribute():
    # The stamp is the documented well-known class attribute, not a resolver-internal
    # detail: a consumer may read it directly.
    for exc, expected in _STAMPED_CONTRACT_ERRORS:
        assert getattr(type(exc), ERROR_KIND_ATTR) is expected


# -- Fallback registry: MRO walk, most-derived wins ----------------------------


def test_registry_resolves_subclass_via_registered_base():
    class _VendorBaseError(Exception):
        pass

    class _VendorDerivedError(_VendorBaseError):
        pass

    register_error_kind(_VendorBaseError, ErrorKind.UNAVAILABLE)
    # A subclass with no stamp of its own inherits the base's registration.
    assert error_kind(_VendorDerivedError()) is ErrorKind.UNAVAILABLE


def test_registry_most_derived_registration_wins():
    class _BaseError(Exception):
        pass

    class _DerivedError(_BaseError):
        pass

    register_error_kind(_BaseError, ErrorKind.UNAVAILABLE)
    register_error_kind(_DerivedError, ErrorKind.CONFLICT)
    # The MRO walk hits the most-derived registered ancestor first.
    assert error_kind(_DerivedError()) is ErrorKind.CONFLICT


def test_builtin_registry_seeds():
    assert error_kind(TimeoutError()) is ErrorKind.TIMED_OUT
    assert error_kind(ConnectionError()) is ErrorKind.UNAVAILABLE
    assert error_kind(ValueError("x")) is ErrorKind.BAD_INPUT
    assert error_kind(TypeError("x")) is ErrorKind.BAD_INPUT
    assert error_kind(PermissionError()) is ErrorKind.UNAUTHORIZED
    assert error_kind(NotImplementedError()) is ErrorKind.UNAVAILABLE


# -- __cause__ recursion + the depth bound -------------------------------------


def _wrap(times: int, leaf: BaseException) -> BaseException:
    """Nest ``leaf`` under ``times`` unclassified RuntimeError ``__cause__`` links."""
    exc: BaseException = leaf
    for _ in range(times):
        wrapper = RuntimeError("opaque wrapper")
        wrapper.__cause__ = exc
        exc = wrapper
    return exc


def test_cause_walk_recovers_typed_error_beneath_wrapper():
    # The core motivation: a typed error projected under a generic wrapper (as the
    # op->tool projection raises ``ToolError`` from the OperationError) still classifies.
    typed = DocumentNotFoundError("k", "n")
    wrapped = _wrap(1, typed)
    assert error_kind(wrapped) is ErrorKind.NOT_FOUND


def test_cause_walk_at_depth_bound_still_resolves():
    # Five cause hops away is within the bound and is recovered.
    typed = DocumentExistsError("k", "n")
    assert error_kind(_wrap(5, typed)) is ErrorKind.CONFLICT


def test_cause_walk_beyond_depth_bound_gives_up():
    # Six hops away is past the bound: the resolver stops rather than spinning an
    # arbitrarily long (or cyclic) chain, and honestly returns UNKNOWN.
    typed = DocumentNotFoundError("k", "n")
    assert error_kind(_wrap(6, typed)) is ErrorKind.UNKNOWN


# -- Fallbacks -----------------------------------------------------------------


def test_bare_exception_is_unknown():
    assert error_kind(Exception("no idea")) is ErrorKind.UNKNOWN


# -- Rename immunity: the fragility this feature kills --------------------------


def test_rename_immunity_pin():
    # Subclass a stamped error under a TOTALLY different name and mutate ``__name__``
    # / ``__qualname__`` — the exact thing that breaks a ``type(e).__name__ == "..."``
    # or message-substring check. ``error_kind`` still resolves via the inherited stamp.
    class _AliasedAwayError(SandboxSessionNotFoundError):
        pass

    _AliasedAwayError.__name__ = "CompletelyUnrelatedError"
    _AliasedAwayError.__qualname__ = "CompletelyUnrelatedError"

    err = _AliasedAwayError("sid")
    assert type(err).__name__ == "CompletelyUnrelatedError"  # the name is gone
    assert type(err).__name__ != "SandboxSessionNotFoundError"
    assert error_kind(err) is ErrorKind.NOT_FOUND  # ...the kind is not


# -- Instance stamp beats class stamp ------------------------------------------


def test_instance_stamp_beats_class_stamp():
    err = ChannelInputError("boom")  # class stamp: BAD_INPUT
    assert error_kind(err) is ErrorKind.BAD_INPUT
    setattr(err, ERROR_KIND_ATTR, ErrorKind.CONFLICT)  # a per-instance override
    assert error_kind(err) is ErrorKind.CONFLICT


def test_a_failed_call_s_result_is_raised_with_its_own_text_and_kind():
    failure = FailedCallResultError("relay", "the relay is down", ErrorKind.UNAVAILABLE)
    assert (str(failure), failure.tool_name) == ("the relay is down", "relay")
    assert error_kind(failure) is ErrorKind.UNAVAILABLE


def test_an_errors_own_kind_is_its_stamp_or_registration_and_never_its_causes():
    wrapper = RuntimeError("the run ended in error")
    wrapper.__cause__ = TimeoutError("no answer")
    assert error_kind(wrapper) is ErrorKind.TIMED_OUT
    assert own_error_kind(wrapper) is None
    assert own_error_kind(TimeoutError("no answer")) is ErrorKind.TIMED_OUT
    setattr(wrapper, ERROR_KIND_ATTR, ErrorKind.CANCELLED)
    assert own_error_kind(wrapper) is ErrorKind.CANCELLED


def test_invalid_stamp_never_masquerades_as_a_real_kind():
    # A garbage stamp is not a recognised member: it is IGNORED (never coerced into a
    # real kind and never raised). Resolution proceeds as if unstamped — here nothing
    # else classifies it, so it lands on UNKNOWN rather than a fabricated value.
    err = ValueError("real builtin below the bad stamp")  # registry would give BAD_INPUT
    setattr(err, ERROR_KIND_ATTR, "not-a-real-kind")
    # The invalid instance stamp is skipped; the builtin registry still classifies it.
    assert error_kind(err) is ErrorKind.BAD_INPUT

    bare = Exception("nothing else to go on")
    setattr(bare, ERROR_KIND_ATTR, "also-bogus")
    assert error_kind(bare) is ErrorKind.UNKNOWN


# -- The transport marker: is_transport_error ----------------------------------


def test_transport_seeds_are_transport_errors():
    from tai42_contract.errors import is_transport_error

    assert is_transport_error(TimeoutError())
    assert is_transport_error(ConnectionError())
    # A builtin subclass inherits its registered ancestor's transport flag.
    assert is_transport_error(ConnectionRefusedError())


def test_client_disconnection_errors_are_transport_errors():
    from tai42_contract.errors import is_transport_error

    assert is_transport_error(ClientDisconnectedError("gone"))
    assert is_transport_error(ClientConnectError("no connect"))


@pytest.mark.parametrize(
    "exc",
    [
        NotImplementedError(),
        ValueError("x"),
        Exception("unregistered"),
        SandboxExecTimeoutError(timeout_seconds=1, stdout_len=0, stderr_len=0),
        SandboxUnavailableError("down"),
        ConnectorClientRequiredError("acme", issuer="https://auth.example.invalid", who="alice"),
        MediaStoreUnavailableError("no store"),
        MultichannelDisabledError(),
        MonitoringReadNotSupportedError("write-only"),
    ],
)
def test_non_transport_failures_are_not_transport_errors(exc: BaseException):
    from tai42_contract.errors import is_transport_error

    assert is_transport_error(exc) is False


def test_states_not_configured_is_not_a_transport_error():
    from tai42_contract.errors import is_transport_error
    from tai42_contract.states.errors import StatesNotConfiguredError

    assert is_transport_error(StatesNotConfiguredError("unbound")) is False


def test_undeclared_pause_is_not_a_transport_error():
    from tai42_contract.errors import is_transport_error
    from tai42_contract.tools.meta import UndeclaredPauseError

    assert is_transport_error(UndeclaredPauseError("t")) is False


def test_transport_reads_no_cause_chain():
    from tai42_contract.errors import is_transport_error

    outer = RuntimeError("re-raised as the caller's own failure")
    outer.__cause__ = TimeoutError()
    assert is_transport_error(outer) is False


def test_a_class_registered_transport_is_a_transport_error():
    from tai42_contract.errors import is_transport_error

    class _SyntheticWireError(Exception):
        pass

    class _SyntheticWireSubError(_SyntheticWireError):
        pass

    register_error_kind(_SyntheticWireError, ErrorKind.UNAVAILABLE, transport=True)
    assert is_transport_error(_SyntheticWireError())
    assert is_transport_error(_SyntheticWireSubError())
    assert error_kind(_SyntheticWireSubError()) is ErrorKind.UNAVAILABLE


def test_a_stamped_class_without_the_marker_is_not_a_transport_error():
    from tai42_contract.errors import is_transport_error

    class _SyntheticBudgetError(Exception):
        __tai_error_kind__ = ErrorKind.TIMED_OUT

    assert error_kind(_SyntheticBudgetError()) is ErrorKind.TIMED_OUT
    assert is_transport_error(_SyntheticBudgetError()) is False


def test_a_stamped_subclass_of_a_registered_transport_class_is_not_a_transport_error():
    from tai42_contract.errors import is_transport_error

    class _SyntheticOwnTimeoutError(TimeoutError):
        __tai_error_kind__ = ErrorKind.TIMED_OUT

    assert is_transport_error(_SyntheticOwnTimeoutError()) is False


def test_the_instance_marker_beats_its_class():
    from tai42_contract.errors import ERROR_TRANSPORT_ATTR, is_transport_error

    err = ClientDisconnectedError("gone")
    setattr(err, ERROR_TRANSPORT_ATTR, False)
    assert is_transport_error(err) is False

    budget = SandboxExecTimeoutError(timeout_seconds=1, stdout_len=0, stderr_len=0)
    setattr(budget, ERROR_TRANSPORT_ATTR, True)
    assert is_transport_error(budget) is True


def test_a_non_bool_marker_raises():
    from tai42_contract.errors import ERROR_TRANSPORT_ATTR, is_transport_error

    err = Exception("bad marker")
    setattr(err, ERROR_TRANSPORT_ATTR, "yes")
    with pytest.raises(TypeError, match="must be a bool, got 'yes'"):
        is_transport_error(err)


def test_the_transport_keyword_leaves_error_kind_unchanged_for_every_seed():
    # The seeds resolve to the same kinds whether or not they are transport failures.
    test_builtin_registry_seeds()


def test_a_refusal_written_for_the_caller_keeps_the_kind_and_the_text_of_its_own_base():
    class _RefusedKeyError(ValueError, CallerFacingError):
        pass

    refusal = _RefusedKeyError("SAMPLE_LIMIT is not a setting")
    assert str(refusal) == "SAMPLE_LIMIT is not a setting"
    assert error_kind(refusal) is ErrorKind.BAD_INPUT
