"""The skeleton's advisory-lock keys are declared once and never collide."""

from __future__ import annotations

from tai42_kit.db import MIGRATION_LOCK_KEY

from tai42_skeleton.db.lock_keys import (
    AGENT_SESSIONS_LOCK_NAMESPACE,
    FIRST_PRINCIPAL_LOCK_KEY,
    MARKETPLACE_LOCK_KEY,
    OWNED_RECORD_LOCK_NAMESPACE,
    PERSON_LIMIT_LOCK_NAMESPACE,
    PRESET_LOCK_NAMESPACE,
    STATE_ATTACHMENTS_LOCK_NAMESPACE,
    TOOL_FOLDER_MOVE_LOCK_KEY,
)

_INT64_MAX = 2**63 - 1
_INT32_MAX = 2**31 - 1


def test_the_single_key_locks_are_distinct_positive_bigints() -> None:
    keys = [MARKETPLACE_LOCK_KEY, FIRST_PRINCIPAL_LOCK_KEY, TOOL_FOLDER_MOVE_LOCK_KEY, MIGRATION_LOCK_KEY]
    assert len(set(keys)) == len(keys)
    assert all(0 < key <= _INT64_MAX for key in keys)


def test_the_two_key_namespaces_are_distinct_positive_int32s() -> None:
    namespaces = [
        PRESET_LOCK_NAMESPACE,
        PERSON_LIMIT_LOCK_NAMESPACE,
        AGENT_SESSIONS_LOCK_NAMESPACE,
        OWNED_RECORD_LOCK_NAMESPACE,
        STATE_ATTACHMENTS_LOCK_NAMESPACE,
    ]
    assert len(set(namespaces)) == len(namespaces)
    assert all(0 < namespace <= _INT32_MAX for namespace in namespaces)
