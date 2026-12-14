"""The index of the error codes on a Claude Code session's log."""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """Every error code the kind writes, and the two the platform writes where an engine's turn does not open."""

    # The engine's start.
    ENGINE_START_FAILED = "engine_start_failed"
    ENGINE_VERSION_MISMATCH = "engine_version_mismatch"
    # The connect of the SDK's client.
    RESUME_FAILED = "resume_failed"
    ENGINE_SERVER_FAILED = "engine_server_failed"
    PLUGIN_LOAD_FAILED = "plugin_load_failed"
    LOGIN_FAILED = "login_failed"
    REMOTE_CONTROL_REFUSED = "remote_control_refused"
    # A write under the session's home.
    HOME_WRITE_FAILED = "home_write_failed"
    # The holder's reader met a ``ProtocolFault``; the relay passed the sandbox's output bound.
    ENGINE_PROTOCOL = "engine_protocol"
    RELAY_KILLED = "relay_killed"
    # A turn, and what it asks of the platform.
    TURN_TIMEOUT = "turn_timeout"
    TURN_BOUND = "turn_bound"
    ENGINE_RESULT_ERROR = "engine_result_error"
    UNKNOWN_ASK = "unknown_ask"
    DESCRIBE_FAILED = "describe_failed"
    # The platform's: its refusal to open a turn the engine began.
    ENGINE_TURN_REFUSED = "engine_turn_refused"
    CREDENTIAL_UNRESOLVED = "credential_unresolved"
    # A rewind.
    REWIND_REFUSED = "rewind_refused"
    # The steps a shutdown owes, carried on ``shutdown_result`` alone.
    TRANSCRIPT_REDACTION_FAILED = "transcript_redaction_failed"
    CREDENTIAL_REMOVAL_FAILED = "credential_removal_failed"
