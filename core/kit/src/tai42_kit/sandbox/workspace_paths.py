"""A session's ``cwd`` or file path resolved against the workspace root it mounts at.

For a provider whose session workspace sits at a fixed POSIX path inside the session's
runtime, as a container's mount point, and for the kit session, which contains every file
verb's path in the workspace on every provider.
"""

from __future__ import annotations

import posixpath

from tai42_contract.sandbox import SandboxPathOutsideWorkspaceError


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
