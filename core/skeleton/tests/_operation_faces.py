"""The operation a registry faces under a tool name, for a test that holds no operation function."""

from __future__ import annotations

from tai42_skeleton.operations.registry import OperationMetadata, OperationRegistry


def faced_operation(registry: OperationRegistry, face_name: str) -> OperationMetadata:
    """The committed operation ``registry`` faces under ``face_name``; fails the test where none does."""
    metadata = registry.face(face_name)
    assert metadata is not None, f"no operation faces under {face_name!r}"
    return metadata
