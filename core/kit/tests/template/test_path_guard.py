"""The store-key guard against a real root: realpath's symlink handling under the anchor."""

from __future__ import annotations

import pytest

import tai42_kit.template.path_guard as path_guard
from tai42_kit.template.path_guard import UnsafeTemplatePathError


def test_safe_path_symlink_escape_rejected(monkeypatch, tmp_path):
    """With ``_TEMPLATE_ROOT`` monkeypatched to a REAL directory (as a
    filesystem-backed store's own root would be), a key through a component that
    symlinks OUTSIDE the root resolves out via realpath and is refused. This
    exercises realpath's symlink handling against a real root — production uses a
    virtual (non-existent) anchor, so its guard is lexical only and this branch
    never fires there; the store layer owns symlink defense for a real root."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.j2").write_text("secret", encoding="utf-8")
    (root / "link").symlink_to(outside)  # a component under-root that escapes
    monkeypatch.setattr(path_guard, "_TEMPLATE_ROOT", str(root))

    with pytest.raises(UnsafeTemplatePathError):
        path_guard.safe_template_path("link/secret.j2")


def test_safe_path_symlink_inside_root_passes(monkeypatch, tmp_path):
    """With ``_TEMPLATE_ROOT`` monkeypatched to a REAL directory, a symlink that
    stays INSIDE the root resolves under-root and is allowed — the guard rejects
    escapes, not every symlink."""
    root = tmp_path / "root"
    (root / "real").mkdir(parents=True)
    (root / "real" / "t.j2").write_text("hi", encoding="utf-8")
    (root / "link").symlink_to(root / "real")
    monkeypatch.setattr(path_guard, "_TEMPLATE_ROOT", str(root))

    assert path_guard.safe_template_path("link/t.j2") == "link/t.j2"
