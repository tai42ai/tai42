"""Root fleet-consistency test — cross-package invariants the per-package
suites cannot see. Each package keeps its own in-package descriptor lockstep
test; this asserts the fleet-wide equalities."""

from __future__ import annotations

import glob
import json
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from tai42_contract.plugins import PluginItemKind
from tai42_kit.plugins import load_plugin_spec, read_dir_docs, validate_docs

ROOT = Path(__file__).resolve().parent.parent
REPO_TREE_URL = "https://github.com/tai42ai/tai42/tree/main"

WORKSPACE_GLOBS = ["core/*", "plugins/*", "e2e"]


def _load_toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _member_dirs() -> list[Path]:
    dirs: list[Path] = []
    for pattern in WORKSPACE_GLOBS:
        for hit in sorted(ROOT.glob(pattern)):
            if hit.is_dir() and (hit / "pyproject.toml").is_file():
                dirs.append(hit)
    return dirs


def _plugin_dirs_with(predicate) -> list[Path]:
    return [
        hit
        for hit in sorted(ROOT.glob("plugins/*"))
        if hit.is_dir() and (hit / "tai-plugin.yml").is_file() and predicate(hit)
    ]


MEMBER_DIRS = _member_dirs()
MEMBER_PATHS = [d.relative_to(ROOT).as_posix() for d in MEMBER_DIRS]

# The two disk-derived fleet sets: a plugins/* dir with a
# pyproject.toml is a PACKAGED workspace member; a plugins/* dir carrying a
# tai-plugin.yml but NO pyproject.toml is a DESCRIPTOR-only component.
PACKAGED_DIRS = _plugin_dirs_with(lambda d: (d / "pyproject.toml").is_file())
DESCRIPTOR_DIRS = _plugin_dirs_with(lambda d: not (d / "pyproject.toml").is_file())
PACKAGED_PATHS = [d.relative_to(ROOT).as_posix() for d in PACKAGED_DIRS]
DESCRIPTOR_PATHS = [d.relative_to(ROOT).as_posix() for d in DESCRIPTOR_DIRS]


def _npm_package_dirs() -> list[Path]:
    """The dirs whose git-tracked ``package.json`` is published to npm: one not marked private."""
    tracked = subprocess.run(
        ["git", "ls-files", "--", ":(glob)*/*/package.json"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return [
        manifest.parent
        for manifest in (ROOT / path for path in sorted(tracked))
        if json.loads(manifest.read_text()).get("private") is not True
    ]


NPM_DIRS = _npm_package_dirs()
NPM_PATHS = [d.relative_to(ROOT).as_posix() for d in NPM_DIRS]

# name -> current pyproject version, over all members (for cap admission)
SIBLING_VERSIONS: dict[str, str] = {}
for _d in MEMBER_DIRS:
    _py = _load_toml(_d / "pyproject.toml")
    SIBLING_VERSIONS[_py["project"]["name"]] = _py["project"]["version"]

# The workspace contract version every descriptor's `contract` range must admit.
CONTRACT_VERSION = SIBLING_VERSIONS["tai42-contract"]


def _root_config() -> dict:
    return json.loads((ROOT / "release-please-config.json").read_text())


def _manifest() -> dict:
    return json.loads((ROOT / ".release-please-manifest.json").read_text())


def _iter_tai42_specifiers(pyproject: dict):
    """Yield (dep_name, SpecifierSet) for every tai42-* requirement across
    dependencies, optional-dependencies, and dependency-groups."""
    from packaging.requirements import Requirement

    project = pyproject.get("project", {})
    buckets: list[str] = list(project.get("dependencies", []))
    for extra_deps in project.get("optional-dependencies", {}).values():
        buckets.extend(extra_deps)
    for group_deps in pyproject.get("dependency-groups", {}).values():
        for item in group_deps:
            if isinstance(item, str):
                buckets.append(item)
    for raw in buckets:
        try:
            req = Requirement(raw)
        except Exception:
            continue
        if req.name.startswith("tai42-"):
            yield req.name, req.specifier


def _plugin_descriptor(plugin_dir: Path) -> tuple[Path, Path]:
    """Return (root_copy, packaged_copy) descriptor paths for a plugin."""
    root_copy = plugin_dir / "tai-plugin.yml"
    packaged = list((plugin_dir / "src").rglob("tai-plugin.yml"))
    assert len(packaged) == 1, f"{plugin_dir}: expected one packaged descriptor, got {packaged}"
    return root_copy, packaged[0]


# ---------------------------------------------------------------- 1. membership


def _workspace_plugin_members() -> set[str]:
    """The plugins/* dirs uv resolves as workspace members, honouring exclude —
    the descriptor-only connector dirs are excluded because they carry no
    pyproject.toml."""
    workspace = _load_toml(ROOT / "pyproject.toml")["tool"]["uv"]["workspace"]
    exclude = set(workspace.get("exclude", []))
    resolved: set[str] = set()
    for pattern in workspace["members"]:
        for hit in glob.glob(str(ROOT / pattern)):
            p = Path(hit)
            rel = p.relative_to(ROOT).as_posix()
            if rel in exclude:
                continue
            if p.is_dir() and (p / "pyproject.toml").is_file():
                resolved.add(rel)
    return {m for m in resolved if m.startswith("plugins/")}


def test_membership_equality():
    """The packaged plugin dirs (a pyproject.toml on disk) are exactly the
    plugins uv carries as workspace members."""
    plugin_members = _workspace_plugin_members()
    assert plugin_members == set(PACKAGED_PATHS), (
        f"workspace plugin members={sorted(plugin_members)} packaged dirs={sorted(PACKAGED_PATHS)}"
    )

    for plugin_dir in PACKAGED_DIRS:
        assert (plugin_dir / "tai-plugin.yml").is_file(), f"{plugin_dir}: missing tai-plugin.yml"


# --------------------------------------------------------------- 2. cap admission


def _assert_cap_admission(member_label: str, pyproject: dict, sibling_versions: dict[str, str]) -> None:
    """Every on-disk tai42-* range admits the workspace sibling's version, so a
    hand-authored range that refuses a sibling is caught."""
    for dep_name, spec in _iter_tai42_specifiers(pyproject):
        if dep_name not in sibling_versions:
            continue  # not a workspace sibling
        sibling_version = sibling_versions[dep_name]
        assert SpecifierSet(str(spec)).contains(sibling_version, prereleases=False), (
            f"{member_label}: {dep_name} {spec} does not admit sibling version {sibling_version}"
        )


@pytest.mark.parametrize("member_dir", PACKAGED_DIRS, ids=PACKAGED_PATHS)
def test_cap_admission(member_dir: Path):
    _assert_cap_admission(member_dir.name, _load_toml(member_dir / "pyproject.toml"), SIBLING_VERSIONS)


def test_cap_admission_refuses_a_range_behind_its_sibling():
    pyproject = {"project": {"name": "tai42-demo", "version": "1.0.0", "dependencies": ["tai42-contract>=8.0,<9"]}}
    with pytest.raises(AssertionError, match=r"does not admit sibling version 9\.0\.0"):
        _assert_cap_admission("demo", pyproject, {"tai42-contract": "9.0.0"})


# ------------------------------------------------------ 3. descriptor lockstep


@pytest.mark.parametrize("plugin_dir", PACKAGED_DIRS, ids=[d.name for d in PACKAGED_DIRS])
def test_descriptor_lockstep(plugin_dir: Path):
    pyproject = _load_toml(plugin_dir / "pyproject.toml")
    name = pyproject["project"]["name"]
    version = pyproject["project"]["version"]
    member_path = plugin_dir.relative_to(ROOT).as_posix()

    root_copy, packaged_copy = _plugin_descriptor(plugin_dir)
    descriptor = yaml.safe_load(root_copy.read_text())

    assert descriptor["package"] == name
    assert str(descriptor["version"]) == version

    # descriptor contract specifier == the pyproject tai42-contract specifier
    # (set equality — specifier ordering is not semantic)
    contract_spec = None
    for dep_name, spec in _iter_tai42_specifiers(pyproject):
        if dep_name == "tai42-contract":
            contract_spec = spec
            break
    assert contract_spec is not None, f"{name}: no tai42-contract dependency"
    assert SpecifierSet(str(descriptor["contract"])) == contract_spec, (
        f"{name}: descriptor contract {descriptor['contract']!r} != pyproject specifier {str(contract_spec)!r}"
    )

    assert descriptor["repository"] == f"{REPO_TREE_URL}/{member_path}"

    # packaged copy byte-identical to the root copy
    assert packaged_copy.read_bytes() == root_copy.read_bytes(), f"{name}: packaged descriptor differs from root copy"

    # both release-please extra-files paths exist on disk
    config_entry = _root_config()["packages"][member_path]
    extra_files = config_entry.get("extra-files", [])
    assert extra_files, f"{name}: plugin must declare extra-files"
    for ef in extra_files:
        assert (plugin_dir / ef["path"]).is_file(), f"{name}: extra-file missing {ef['path']}"


# ------------------------------------------------------------- 4. manifest sanity


def test_manifest_sanity():
    config_keys = set(_root_config()["packages"].keys())
    manifest = _manifest()
    manifest_keys = set(manifest.keys())

    # The release-please universe = packaged workspace members (core/*, e2e, and
    # every packaged plugin), the descriptor-only plugin dirs and the npm packages.
    expected = set(MEMBER_PATHS) | set(DESCRIPTOR_PATHS) | set(NPM_PATHS)
    assert config_keys == manifest_keys == expected, (
        f"config={sorted(config_keys)} manifest={sorted(manifest_keys)} expected={sorted(expected)}"
    )

    # Packaged members: the manifest never runs ahead of the built version.
    member_versions = {
        d.relative_to(ROOT).as_posix(): _load_toml(d / "pyproject.toml")["project"]["version"] for d in MEMBER_DIRS
    }
    for key, version in member_versions.items():
        assert Version(manifest[key]) <= Version(version), (
            f"manifest {key}={manifest[key]} exceeds member version {version}"
        )

    # Descriptor components: manifest == yml version == version.txt (release-please
    # `simple` bumps version.txt; the yml stays canonical — drift is loud).
    for desc_dir in DESCRIPTOR_DIRS:
        path = desc_dir.relative_to(ROOT).as_posix()
        spec = load_plugin_spec(desc_dir / "tai-plugin.yml")
        version_txt = (desc_dir / "version.txt").read_text().strip()
        assert manifest[path] == spec.version == version_txt, (
            f"{path}: manifest={manifest[path]} yml={spec.version} version.txt={version_txt}"
        )


@pytest.mark.parametrize("package_dir", NPM_DIRS, ids=NPM_PATHS)
def test_npm_package_releases_under_its_own_name(package_dir: Path):
    path = package_dir.relative_to(ROOT).as_posix()
    entry = _root_config()["packages"][path]
    package = json.loads((package_dir / "package.json").read_text())

    assert entry["release-type"] == "node"
    assert entry["package-name"] == package["name"]
    assert _manifest()[path] == package["version"], f"{path}: manifest={_manifest()[path]} != {package['version']}"
    for sidecar in ("LICENSE", "NOTICE", "README.md", "CHANGELOG.md"):
        assert (package_dir / sidecar).is_file(), f"{path}: missing {sidecar}"


@pytest.mark.parametrize("package_dir", NPM_DIRS, ids=NPM_PATHS)
def test_npm_package_tag_reaches_the_npm_lane_alone(package_dir: Path):
    path = package_dir.relative_to(ROOT).as_posix()
    tag = f"{_root_config()['packages'][path]['component']}-v*"
    workflows = ROOT / ".github" / "workflows"

    def tags(workflow: str) -> list[str]:
        # YAML 1.1 reads the bare key ``on`` as the boolean true.
        return yaml.safe_load((workflows / workflow).read_text())[True]["push"]["tags"]

    assert tag in tags("release-npm.yml")
    assert tags("release.yml")[-1] == f"!{tag}"


def test_release_pr_is_rebuilt_on_every_target_branch_push():
    # sync-lock derives the release PR's ranges from the tree the PR was built on;
    # a PR left at an older base would merge ranges that no longer match main.
    assert _root_config().get("always-update") is True


# A directory that never enters a member's published artifact never attributes a release to it.
_UNPUBLISHED_SUBDIRS = ("tests", "examples")


@pytest.mark.parametrize("member_dir", [*MEMBER_DIRS, *NPM_DIRS], ids=[*MEMBER_PATHS, *NPM_PATHS])
def test_a_members_unpublished_trees_attribute_no_release(member_dir: Path):
    path = member_dir.relative_to(ROOT).as_posix()
    excluded = _root_config()["packages"][path].get("exclude-paths", [])
    for sub in _UNPUBLISHED_SUBDIRS:
        if (member_dir / sub).is_dir():
            assert f"{path}/{sub}" in excluded, f"{path}: release-please exclude-paths lacks {path}/{sub}"
    for excluded_path in excluded:
        assert excluded_path.startswith(f"{path}/"), f"{path}: exclude-path {excluded_path} is outside the member"


# ---------------------------------------------------- 6. descriptor-only plugins


@pytest.mark.parametrize("plugin_dir", DESCRIPTOR_DIRS, ids=[d.name for d in DESCRIPTOR_DIRS])
def test_descriptor_only_plugins(plugin_dir: Path):
    """A descriptor-only plugin: a valid package-less spec, a first-party docs
    tree, the required sidecar files, version lockstep, and a contract range that
    admits the workspace contract version — none where every item is an
    ``mcp-server`` item, which imports no contract.

    A descriptor-only component carries no pyproject pin to preserve, so a declared
    on-disk ``contract:`` range is held to admitting the workspace contract, and a
    hand-authored pin refusing the contract is caught."""
    spec = load_plugin_spec(plugin_dir / "tai-plugin.yml")
    assert spec.package is None, f"{plugin_dir.name}: descriptor plugin must carry no package"

    validate_docs(read_dir_docs(plugin_dir), first_party=True)

    for sidecar in ("LICENSE", "icon.png", "CHANGELOG.md", "version.txt"):
        assert (plugin_dir / sidecar).is_file(), f"{plugin_dir.name}: missing {sidecar}"

    version_txt = (plugin_dir / "version.txt").read_text().strip()
    assert version_txt == spec.version, f"{plugin_dir.name}: version.txt={version_txt} != yml version {spec.version}"

    if all(item.kind is PluginItemKind.MCP_SERVER for item in spec.provides):
        assert spec.contract is None, f"{plugin_dir.name}: an all-mcp-server plugin declares no contract range"
        return
    assert spec.contract is not None, f"{plugin_dir.name}: descriptor plugin must declare a contract range"
    assert SpecifierSet(spec.contract).contains(CONTRACT_VERSION, prereleases=True), (
        f"{plugin_dir.name}: contract {spec.contract!r} does not admit workspace contract {CONTRACT_VERSION}"
    )


# --------------------------------------------------- 5. harness API presence

HARNESS_API = {
    "tai42_e2e.stack": ["TaiStack"],
    "tai42_e2e.topology": [
        "Infra",
        "StackConfig",
        "StackResources",
        "Topology",
        "InfraUnavailableError",
    ],
    "tai42_e2e.binaries": ["tai_bin", "uvicorn_bin", "spawn_expect_refusal"],
    "tai42_e2e.booting": ["allocate_and_build", "boot_stack"],
    "tai42_e2e.manifests": [
        "build_replicas_stack",
        "build_accounts_stack",
        "build_studio_stack",
        "PROBE_TOOLS_TITLE",
    ],
    "tai42_e2e.harness": [
        "connect_infra",
        "allocate_resources",
        "release_resources",
    ],
    "tai42_e2e.seeding": [
        "seed_owner_and_key",
        "seed_bootstrap_key",
        "seed_route_rows",
        "seed_studio_auth",
    ],
    "tai42_e2e.settings": ["HarnessSettings"],
    "tai42_e2e.variants": [
        "Variants",
        "resolve_variants",
        "BusWorker",
        "bus_census",
        "BACKENDS",
        "IDENTITIES",
        "STORAGES",
        "short_presence_ttl_env",
    ],
    "tai42_e2e_waiting": ["wait_for", "wait_for_async", "WaitTimeoutError", "align_to_window"],
    "tai42_e2e.httpapi": ["ApiClient"],
    "tai42_e2e.llmstub": ["LlmStub"],
    "tai42_e2e.tcprelay": ["TcpRelay", "wait_relay_ready"],
    "tai42_e2e.diagnostics": ["track", "register", "unregister", "report"],
    "tai42_e2e.rabbitx": ["RabbitAdmin"],
    "tai42_e2e.pkgsource": [
        "BuiltWheel",
        "BuiltTarball",
        "FixturePackageIndex",
        "build_fixture_wheel",
        "build_fixture_source_tarball",
    ],
    "tai42_e2e.pytest_plugin": [],
    "tai42_e2e.oauth_mcp_server": ["OAuthMcpServer", "Controls", "Counters"],
}


def test_harness_public_api_present():
    import importlib

    for module_name, names in HARNESS_API.items():
        module = importlib.import_module(module_name)
        for name in names:
            assert hasattr(module, name), f"{module_name}.{name} missing from public API"


# --------------------------------------------------- 7. coverage floor precision

FLOOR_DIRS = [
    d
    for d in MEMBER_DIRS
    if "fail_under" in _load_toml(d / "pyproject.toml").get("tool", {}).get("coverage", {}).get("report", {})
]


@pytest.mark.parametrize("member_dir", FLOOR_DIRS, ids=[d.relative_to(ROOT).as_posix() for d in FLOOR_DIRS])
def test_coverage_floor_binds_at_its_declared_value(member_dir: Path):
    """coverage.py fails a run only when the total ROUNDED to the report
    ``precision`` is below ``fail_under``; the default precision of 0 lets a
    95 floor pass a 94.6 total. Every member that declares a floor declares a
    precision of at least two decimals, so the floor binds at its stated value."""
    report = _load_toml(member_dir / "pyproject.toml")["tool"]["coverage"]["report"]
    precision = report.get("precision", 0)
    assert precision >= 2, (
        f"{member_dir.relative_to(ROOT)}: [tool.coverage.report] fail_under={report['fail_under']} "
        f"needs precision >= 2 (found {precision!r}) for the floor to bind"
    )
