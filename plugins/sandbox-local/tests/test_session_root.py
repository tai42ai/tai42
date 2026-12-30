"""The session's root over a fake host tree: what each mount is made on, in which order, and what is left alone.

:class:`_TreeMounts` stands for the kernel: a mount at a directory covers it with a copy of its source.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from tai42_sandbox_local.session_root import DiskMount, RootPlan, SystemMounts, build_session_root


class _TreeMounts:
    """Mounts made as copies, each recorded by its target under ``mount_point``."""

    def __init__(self, mount_point: Path) -> None:
        self._mount_point = mount_point
        self._covered = 0
        self.made: list[tuple[str, str]] = []

    def _cover(self, what: str, target: str) -> None:
        self.made.append((what, os.path.normpath(os.path.join("/", os.path.relpath(target, self._mount_point)))))
        self._covered += 1
        os.rename(target, self._mount_point.parent / f"covered-{self._covered}")

    def bind(self, source: str, target: str) -> None:
        # Read before the cover: a source may lie under its target.
        is_directory = os.path.isdir(source)
        self._cover("bind", target)
        if is_directory:
            shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns("compute"))
        else:
            shutil.copyfile(source, target)

    def make_read_only(self, target: str) -> None:
        self.made.append(("read-only", "/" + os.path.relpath(target, self._mount_point)))

    def tmpfs(self, target: str, mode: int) -> None:
        self._cover(f"tmpfs {mode:o}", target)
        os.mkdir(target)

    def proc(self, target: str) -> None:
        self._cover("proc", target)
        os.mkdir(target)


class _Built:
    """A host tree and the root built over it."""

    def __init__(self, base: Path) -> None:
        self.host = base / "host"
        for directory in ("etc", "home/alice/docs", "proc/1", "srv/root/other", "tmp/shared", "usr/bin", "compute"):
            (self.host / directory).mkdir(parents=True)
        (self.host / "bin").symlink_to("usr/bin")
        (self.host / "usr/bin/tool").write_text("tool")
        (self.host / "etc/resolv.conf").write_text("nameserver 10.0.0.1\n")
        (self.host / "swapfile").write_text("")
        self.disks = base / "disks"
        for disk in ("workspace", "home", "prepared"):
            (self.disks / disk).mkdir(parents=True)
            (self.disks / disk / f"in-{disk}").write_text(disk)
        self.root = self.host / "compute" / "root"
        self.root.mkdir()
        self.mounts = _TreeMounts(self.root)

    def build(self, home_path: str, *, hidden: str = "/srv/root", prepared: str | None = None) -> None:
        disks = [
            DiskMount(str(self.disks / "workspace"), "/workspace"),
            DiskMount(str(self.disks / "home"), home_path),
        ]
        if prepared is not None:
            disks.append(DiskMount(str(self.disks / "prepared"), prepared, read_only=True))
        plan = RootPlan(mount_point=str(self.root), hidden=hidden, disks=tuple(disks), resolver="192.0.2.53")
        build_session_root(plan, self.mounts, host=str(self.host))

    def entries(self, path: str) -> list[str]:
        return sorted(os.listdir(self.root / path.lstrip("/")))


@pytest.fixture
def built(tmp_path: Path) -> _Built:
    return _Built(tmp_path)


def test_the_hosts_entries_are_bound_and_the_sessions_own_stand_over_them(built: _Built) -> None:
    host_before = sorted(path.relative_to(built.host) for path in built.host.rglob("*"))
    built.build("/home/alice", prepared="/srv/root/.tai-env/key")

    assert built.mounts.made[0][0] == "tmpfs 755"
    assert built.entries("/") == [
        *(".tai42", "bin", "compute", "etc", "home", "proc", "srv", "swapfile", "tmp", "usr", "workspace"),
    ]
    assert os.readlink(built.root / "bin") == "usr/bin"
    assert (built.root / "usr/bin/tool").read_text() == "tool"
    assert built.entries("/workspace") == ["in-workspace"]
    assert built.entries("/home/alice") == ["in-home"]
    assert built.entries("/srv/root") == [".tai-env"]
    assert built.entries("/srv/root/.tai-env/key") == ["in-prepared"]
    assert ("read-only", "/srv/root/.tai-env/key") in built.mounts.made
    assert ("tmpfs 1777", "/tmp") in built.mounts.made
    assert built.entries("/tmp") == []
    assert (built.root / "etc/resolv.conf").read_text() == "nameserver 192.0.2.53\n"
    # The host's tree is what it was, the root built on its mount point aside.
    after = {path.relative_to(built.host) for path in built.host.rglob("*")}
    assert sorted(p for p in after if p.parts[0] != "compute") == [p for p in host_before if p.parts[0] != "compute"]


def test_the_platform_s_private_directory_is_a_tmpfs_apart_from_the_temp_folder(built: _Built) -> None:
    built.build("/home/alice")
    own = [target for what, target in built.mounts.made if what == "tmpfs 1777"]
    assert sorted(own) == ["/.tai42", "/tmp"]
    assert built.entries("/.tai42") == []


def test_a_root_of_one_writable_disk_at_its_own_path(built: _Built) -> None:
    tree = "/srv/root/.tai-env/key"
    plan = RootPlan(str(built.root), "/srv/root", (DiskMount(str(built.disks / "prepared"), tree),), "192.0.2.53")
    build_session_root(plan, built.mounts, host=str(built.host))
    assert built.entries(tree) == ["in-prepared"]
    assert "read-only" not in [what for what, _target in built.mounts.made]
    assert "workspace" not in built.entries("/")


def test_the_hosts_processes_are_never_bound(built: _Built) -> None:
    built.build("/home/alice")
    assert [what for what, target in built.mounts.made if target == "/proc"] == ["proc"]
    assert built.entries("/proc") == []


def test_a_missing_home_is_made_in_a_shadow_of_its_deepest_present_ancestor(built: _Built) -> None:
    built.build("/home/session/deep")
    made = built.mounts.made
    shadow = made.index(("tmpfs 755", "/home"))
    assert made[shadow + 1] == ("bind", "/home/alice")
    assert made.index(("bind", "/home/session/deep")) > shadow
    assert built.entries("/home") == ["alice", "session"]
    assert built.entries("/home/alice") == ["docs"]
    assert built.entries("/home/session/deep") == ["in-home"]
    assert not (built.host / "home/session").exists()


def test_a_home_missing_from_the_top_needs_no_shadow(built: _Built) -> None:
    built.build("/sandbox/home")
    assert built.entries("/sandbox/home") == ["in-home"]
    assert [target for what, target in built.mounts.made if what == "tmpfs 755"] == ["/", "/srv/root"]


@pytest.mark.parametrize(
    ("home_path", "hidden"),
    [("/home/session", "/home/alice/root"), ("/home/session/deep/er", "/home/root"), ("/home/session", "/home/root")],
)
def test_a_shadowed_ancestor_never_brings_the_hidden_directory_back(built: _Built, home_path: str, hidden: str) -> None:
    (built.host / hidden.lstrip("/") / "other-session").mkdir(parents=True)
    built.build(home_path, hidden=hidden)
    assert built.entries(hidden) == []
    assert built.entries(home_path) == ["in-home"]


@pytest.mark.parametrize(
    ("home_path", "hidden"), [("/home/alice", "/home/alice/root"), ("/home/alice", "/tmp/root"), ("/tmp/home", "/srv")]
)
def test_no_mount_of_the_session_covers_another(built: _Built, home_path: str, hidden: str) -> None:
    (built.host / hidden.lstrip("/")).mkdir(parents=True, exist_ok=True)
    prepared = f"{hidden}/.tai-env/key"
    built.build(home_path, hidden=hidden, prepared=prepared)
    assert built.entries(prepared) == ["in-prepared"]
    assert "in-home" in built.entries(home_path)
    assert built.entries("/workspace") == ["in-workspace"]


def test_a_place_the_host_reaches_by_a_link_is_mounted_where_the_link_leads(built: _Built) -> None:
    (built.host / "var/home/bob").mkdir(parents=True)
    (built.host / "people").symlink_to("var/home")
    (built.host / "run").mkdir()
    (built.host / "etc/resolv.conf").rename(built.host / "run/resolv.conf")
    (built.host / "etc/resolv.conf").symlink_to("../run/resolv.conf")
    built.build("/people/bob")
    assert built.entries("/var/home/bob") == ["in-home"]
    assert os.readlink(built.root / "people") == "var/home"
    assert (built.root / "run/resolv.conf").read_text() == "nameserver 192.0.2.53\n"


def test_a_host_without_a_resolver_file_gets_one(built: _Built) -> None:
    (built.host / "etc/resolv.conf").unlink()
    built.build("/home/alice")
    assert (built.root / "etc/resolv.conf").read_text() == "nameserver 192.0.2.53\n"
    assert not (built.host / "etc/resolv.conf").exists()


def test_a_mount_the_kernel_refuses_raises_with_its_error_and_what_was_asked(tmp_path: Path) -> None:
    mounts, gone = SystemMounts(), str(tmp_path / "gone")
    for attempt, asked in (
        (lambda: mounts.bind(str(tmp_path), gone), f"mounting {tmp_path} at {gone}"),
        (lambda: mounts.tmpfs(gone, 0o755), f"mounting tmpfs at {gone}"),
        (lambda: mounts.proc(gone), f"mounting proc at {gone}"),
        (lambda: mounts.detach(gone), f"unmounting {gone}"),
        (lambda: mounts.make_read_only(gone), "No such file or directory"),
    ):
        with pytest.raises(FileNotFoundError) as failed:
            attempt()
        assert asked in str(failed.value)
