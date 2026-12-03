"""A session's ``cwd`` or file path resolved against the workspace root it mounts at.

For a provider whose session workspace sits at a fixed POSIX path inside the session's
runtime, as a container's mount point, and for the kit session, which contains every file
verb's path in the workspace on every provider. For a provider whose workspace is a directory
of the host it runs on, the path as the host's filesystem resolves it, every link followed.
"""

from __future__ import annotations

import os
import posixpath

from tai42_contract.sandbox import SandboxPathOutsideWorkspaceError

from tai42_kit.sandbox.session_marker import check_not_marker_through_link


def resolve_workspace_path(path: str, *, root: str, contain_absolute: bool = False) -> str:
    """Resolve a ``cwd`` / file ``path`` against the workspace ``root``.

    A relative value resolves under ``root`` with containment enforced (an escaping ``..`` is
    refused with :class:`SandboxPathOutsideWorkspaceError`). An absolute value is returned
    unchanged as the caller's own responsibility — the ``cwd`` rule — unless
    ``contain_absolute``, the file verbs' rule, which refuses one resolving outside ``root`` too.
    """
    if path.startswith("/") and not contain_absolute:
        return path
    resolved = posixpath.normpath(posixpath.join(root, path))
    if resolved != root and not resolved.startswith(root + "/"):
        raise SandboxPathOutsideWorkspaceError(path, root)
    return resolved


def resolve_host_workspace_path(path: str, *, root: str) -> str:
    """``path`` joined to the host directory ``root`` and resolved by the host, every link followed.

    ``root`` is the workspace directory's own resolved path. A resolved path outside ``root`` is refused with
    :class:`SandboxPathOutsideWorkspaceError`, so neither ``..`` nor a link walks out of the workspace.
    """
    resolved = os.path.realpath(os.path.join(root, path))
    if resolved != root and not resolved.startswith(root + os.sep):
        raise SandboxPathOutsideWorkspaceError(path, root)
    return resolved


def resolve_host_transfer_path(path: str, *, root: str) -> str:
    """The host path a file transfer of ``path`` acts on: :func:`resolve_host_workspace_path`'s.

    One its links resolve to the platform's marker is refused as well.
    """
    resolved = resolve_host_workspace_path(path, root=root)
    named = os.path.normpath(os.path.join(root, path))
    check_not_marker_through_link(resolved, named=named, root=root, path=path)
    return resolved
