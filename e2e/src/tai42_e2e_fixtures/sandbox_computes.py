"""Where the fake sandbox provider's computes lie under its root, and the record each create wrote there.

The compute directories lie in ``.compute``: the workspace-key charset forbids a leading dot, so no
disk is ever named like the control directory.
"""

from __future__ import annotations

from pathlib import Path

from tai42_kit.sandbox import ComputeRecord, list_compute_directories_of_key
from tai42_kit.sandbox.host_compute_record import RECORD_NAME

_COMPUTE_SUBDIR = ".compute"


def compute_parent(root: str) -> Path:
    """The control directory the compute directories lie in under the provider's ``root``."""
    return Path(root, _COMPUTE_SUBDIR)


def compute_records(root: str, workspace_key: str) -> list[ComputeRecord]:
    """The records of ``workspace_key``'s computes standing under ``root`` now, as each create wrote it."""
    return [
        ComputeRecord.model_validate_json(Path(directory, RECORD_NAME).read_text(encoding="utf-8"))
        for directory in list_compute_directories_of_key(compute_parent(root), workspace_key)
    ]


def created_hosts(root: str, workspace_key: str, field: str) -> list[str]:
    """The host names ``field`` of the spec held at the create of ``workspace_key``'s one compute under ``root``."""
    (record,) = compute_records(root, workspace_key)
    hosts = record.fields[field]
    assert isinstance(hosts, list)
    return [str(host) for host in hosts]


__all__ = ["compute_parent", "compute_records", "created_hosts"]
