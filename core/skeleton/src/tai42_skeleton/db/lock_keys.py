"""The skeleton's PostgreSQL advisory-lock keys, declared in one place.

Session- and transaction-scoped advisory locks share one key space per database, and
every skeleton store binds the skeleton component's database, so each single-bigint key
here differs from every other one, the kit's migration-runner key included.
``PRESET_LOCK_NAMESPACE``, ``PERSON_LIMIT_LOCK_NAMESPACE``, ``OWNED_RECORD_LOCK_NAMESPACE``,
``AGENT_SESSIONS_LOCK_NAMESPACE`` and ``STATE_ATTACHMENTS_LOCK_NAMESPACE`` are each the int32 first
half of a two-key lock (:func:`tai42_skeleton.db.locks.advisory_names_lock`), a key space PostgreSQL
keeps apart from the single-bigint one; they differ from each other, as the states component's
database may be the skeleton's. A plugin declares its own keys.
"""

from __future__ import annotations

from typing import Final

from tai42_kit.db import MIGRATION_LOCK_KEY

# The fleet-wide session lock serializing marketplace install/update/uninstall.
MARKETPLACE_LOCK_KEY: Final = 0x7461695F6D6B7470  # "tai_mktp"

# The transaction lock serializing the first-principal insert and every
# last-admin-guarded principal mutation.
FIRST_PRINCIPAL_LOCK_KEY: Final = 0x4143_5052494E43  # "ACPRINC"

# The transaction lock serializing the tool-folder moves, each of which judges the tree the one before it left.
TOOL_FOLDER_MOVE_LOCK_KEY: Final = 0x746C666C64726D76  # "tlfldrmv"

# The namespace every preset write claims the names it binds under in (``advisory_names_lock``).
PRESET_LOCK_NAMESPACE: Final = 0x70736574  # "pset"

# The namespace a person's counted-limit seams lock the person in (``advisory_name_lock``).
PERSON_LIMIT_LOCK_NAMESPACE: Final = 0x7072736E  # "prsn"

# The namespace every writer of an owned record locks it in: an administrator's act, an end's pass, its owner's write.
OWNED_RECORD_LOCK_NAMESPACE: Final = 0x6F776E64  # "ownd"

# The namespace a template's open-sessions count and a session's insert of it lock the template in.
AGENT_SESSIONS_LOCK_NAMESPACE: Final = 0x61676E74  # "agnt"

# The namespace of the one fleet-wide lock over the states store's attachments and the door
# bindings judged against them (``advisory_name_lock`` on the states component's database).
STATE_ATTACHMENTS_LOCK_NAMESPACE: Final = 0x73617474  # "satt"

__all__ = [
    "AGENT_SESSIONS_LOCK_NAMESPACE",
    "FIRST_PRINCIPAL_LOCK_KEY",
    "MARKETPLACE_LOCK_KEY",
    "MIGRATION_LOCK_KEY",
    "OWNED_RECORD_LOCK_NAMESPACE",
    "PERSON_LIMIT_LOCK_NAMESPACE",
    "PRESET_LOCK_NAMESPACE",
    "STATE_ATTACHMENTS_LOCK_NAMESPACE",
    "TOOL_FOLDER_MOVE_LOCK_KEY",
]
