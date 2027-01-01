"""The shipped packages of a workspace, read from small made-up workspaces."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _whole_repo_checks.shipped import ShippedPackage, shipped_packages, tracked_files, web_packages


def _workspace(root: Path, *files: str) -> Path:
    (root / "pyproject.toml").write_text('[tool.uv.workspace]\nmembers = ["packages/*"]\n', encoding="utf-8")
    for file in files:
        path = root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    return root


def test_each_package_names_its_modules_with_or_without_an_init_file(tmp_path: Path) -> None:
    source = "packages/alpha/src"
    root = _workspace(
        tmp_path,
        "packages/alpha/pyproject.toml",
        f"{source}/alpha/__init__.py",
        f"{source}/alpha/bare/deep.py",
        f"{source}/alpha_extra/__init__.py",
        "packages/alpha/tests/test_alpha.py",
        "packages/descriptor/plugin.yml",
    )
    (root / source / "alpha" / "untracked.py").touch()
    member = Path("packages/alpha")
    assert shipped_packages(root) == [
        ShippedPackage(
            "alpha",
            member,
            {"alpha": Path(source, "alpha/__init__.py"), "alpha.bare.deep": Path(source, "alpha/bare/deep.py")},
        ),
        ShippedPackage("alpha_extra", member, {"alpha_extra": Path(source, "alpha_extra/__init__.py")}),
    ]


def test_a_member_with_no_tracked_module_is_refused(tmp_path: Path) -> None:
    root = _workspace(tmp_path, "packages/alpha/pyproject.toml")
    with pytest.raises(FileNotFoundError, match="packages/alpha has no tracked module"):
        shipped_packages(root)


def test_a_workspace_with_no_member_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="no workspace member"):
        shipped_packages(_workspace(tmp_path))


def test_only_the_tracked_files_a_pattern_matches_are_listed(tmp_path: Path) -> None:
    root = _workspace(tmp_path, "a.ts", "deep/b.tsx", "c.py")
    (root / "untracked.ts").touch()
    assert tracked_files(root, "*.ts", "*.tsx") == [Path("a.ts"), Path("deep/b.tsx")]


def test_a_web_file_stands_in_the_nearest_package_above_it_or_the_repository_itself(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path,
        "one/package.json",
        "one/deep/a.ts",
        "one/two/package.json",
        "one/two/b.mjs",
        "bare/c.js",
        "bare/lib/d.js",
    )
    assert web_packages(root) == {
        Path("bare/c.js"): Path("."),
        Path("bare/lib/d.js"): Path("."),
        Path("one/deep/a.ts"): Path("one"),
        Path("one/two/b.mjs"): Path("one/two"),
    }
