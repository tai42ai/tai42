"""A prepared environment as an image built on the engine: its Dockerfile and query, the build under the filter's lock,
the hit, the failure's last lines, the removal by tag and the listing."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from collections.abc import AsyncIterator
from ipaddress import ip_network
from itertools import takewhile
from typing import Any

import aiohttp
import pytest
from aiodocker.exceptions import DockerError
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    SandboxError,
    SandboxRefusedError,
)
from tai42_kit.sandbox import ListedEnvironment, ReadyEnvironment, put_reach_in_force
from tai42_kit.sandbox.claims import ClaimLostError
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose
from tai42_kit.sandbox.environment import MaterialisationCommand, materialisation_commands
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.sandbox.reach_in_force import reach_in_force

from tai42_sandbox_docker.environment_image import (
    build_context,
    build_params,
    environment_dockerfile,
    environment_mount,
    environment_tag,
    read_build_output,
)
from tai42_sandbox_docker.installed_filter import installed_filter
from tai42_sandbox_docker.netfilter import RESOLVERS_SCRIPT
from tai42_sandbox_docker.provider import DockerSandbox

from .conftest import NETFILTER_IMAGE, FakeDocker, FakeImage, docker_sandbox, session_spec

_ENGINE = "tcp://engine:2376"
_DIGEST = "a" * 64
_KEY = f"sha256:{_DIGEST}"
_TAG = f"tai-env:{_DIGEST}"
_BASE = "python:3.13-slim"


def _definition(
    *, apt: tuple[str, ...] = (), pip: tuple[str, ...] = (), npm: tuple[str, ...] = ()
) -> PreparedEnvironment:
    return PreparedEnvironment(
        base_image=_BASE,
        packages=PreparedEnvironmentPackages(apt=list(apt), pip=list(pip), npm=list(npm)),
        home_path="/home/user",
    )


def _provider(fake_docker: FakeDocker) -> DockerSandbox:
    fake_docker.seed_image(_BASE, user="app")
    return docker_sandbox(fake_docker)


async def _prepare(sandbox: DockerSandbox, definition: PreparedEnvironment) -> ReadyEnvironment:
    return await sandbox._prepare_environment(definition, _KEY, no_claim_to_lose, isolation="container")


async def _lines(*messages: dict[str, Any]) -> AsyncIterator[bytes]:
    for message in messages:
        yield json.dumps(message).encode() + b"\r\n"


# -- the image's name, mount, Dockerfile and query ----------------------------------------


def test_an_environment_image_is_tagged_with_its_key_s_digest() -> None:
    assert environment_tag(_KEY) == _TAG


def test_a_key_that_is_no_sha256_digest_names_no_image() -> None:
    with pytest.raises(SandboxError, match="is a sha256 digest, not 'md5:abc'"):
        environment_tag("md5:abc")


@pytest.mark.parametrize(
    ("definition", "mount"),
    [
        (_definition(pip=("six",)), "/opt/tai-env"),
        (_definition(npm=("left-pad",)), "/opt/tai-env"),
        (_definition(apt=("jq",)), None),
        (_definition(), None),
    ],
    ids=["pip", "npm", "apt-only", "none"],
)
def test_an_environment_is_mounted_only_where_it_installs_pip_or_npm_packages(
    definition: PreparedEnvironment, mount: str | None
) -> None:
    assert environment_mount(definition) == mount


def test_the_dockerfile_installs_every_package_list_as_root_then_runs_as_the_base_image_s_user() -> None:
    dockerfile = environment_dockerfile(_definition(apt=("jq", "curl"), pip=("six",), npm=("left-pad",)), "app")
    commands = materialisation_commands(_definition(pip=("six",)), "/x")
    [script] = [command.argv[2] for command in commands if command.argv[1] == "-c"]
    assert dockerfile.splitlines() == [
        f"FROM {_BASE}",
        "USER root",
        'RUN ["apt-get", "update"]',
        'RUN ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "--no-install-recommends", "jq", '
        '"curl"]',
        'RUN ["python3", "-m", "venv", "--system-site-packages", "/opt/tai-env/venv"]',
        f'RUN ["python3", "-c", {json.dumps(script)}, "/opt/tai-env/venv"]',
        'RUN ["env", "PYTHONNOUSERSITE=1", "/opt/tai-env/venv/bin/python3", "-m", "pip", "install", "--no-user", '
        '"--prefix", "/opt/tai-env/venv", "--target", "", "six"]',
        'RUN ["npm", "install", "-g", "--prefix", "/opt/tai-env/node", "--bin-links", "left-pad"]',
        "USER app",
    ]


def test_the_dockerfile_of_a_base_image_run_as_root_ends_as_root() -> None:
    assert environment_dockerfile(_definition(), "").splitlines() == [f"FROM {_BASE}", "USER root", "USER root"]


def _command_of(step: str) -> MaterialisationCommand:
    """The command a ``RUN`` line runs: its arguments, after the variables ``env`` sets where it opens the line."""
    argv = json.loads(step.removeprefix("RUN "))
    if argv[0] != "env":
        return MaterialisationCommand(tuple(argv))
    assignments = list(takewhile(lambda argument: "=" in argument, argv[1:]))
    env = dict(assignment.split("=", 1) for assignment in assignments)
    return MaterialisationCommand(tuple(argv[1 + len(assignments) :]), env)


def test_each_of_the_kit_s_commands_is_one_line_that_gives_the_command_back() -> None:
    definition = _definition(pip=("six",), npm=("left-pad",))
    steps = [line for line in environment_dockerfile(definition, "").splitlines() if line.startswith("RUN ")]
    assert [_command_of(step) for step in steps] == materialisation_commands(definition, "/opt/tai-env")


def test_a_package_name_is_one_argument_of_its_step_whatever_it_holds() -> None:
    dockerfile = environment_dockerfile(_definition(pip=('six" && touch /x',)), "")
    [install] = [line for line in dockerfile.splitlines() if '"install"' in line]
    assert install.endswith(', "--target", "", "six\\" && touch /x"]')


def test_the_build_context_holds_the_dockerfile_alone() -> None:
    with tarfile.open(fileobj=io.BytesIO(build_context("FROM x\n"))) as tar:
        assert tar.getnames() == ["Dockerfile"]
        member = tar.extractfile("Dockerfile")
        assert member is not None
        assert member.read() == b"FROM x\n"


def test_the_build_s_query_names_the_tag_the_markers_and_the_network() -> None:
    assert build_params(_KEY, "tai-sbx-egress") == {
        "t": _TAG,
        "labels": json.dumps({"tai42.sandbox": "1", "tai42.sandbox.environment": _KEY}),
        "networkmode": "tai-sbx-egress",
        "rm": "1",
        "forcerm": "1",
    }


# -- the build's output -----------------------------------------------------------------


async def test_the_build_s_output_renews_the_claim_at_each_step() -> None:
    renewals: list[None] = []

    async def _renew() -> None:
        renewals.append(None)

    await read_build_output(
        _lines({"stream": "Step 1/2 : FROM x\n"}, {"stream": " ---> abc\n"}, {"stream": "Step 2/2 : USER root\n"}),
        _KEY,
        _renew,
    )
    assert len(renewals) == 2


async def test_a_build_error_raises_with_the_build_s_last_output_lines_and_no_colour_code() -> None:
    lines = [{"stream": f"line {n}\n"} for n in range(30)]
    error = {"errorDetail": {"code": 7, "message": "returned 7"}, "error": "returned 7"}
    with pytest.raises(SandboxError) as raised:
        await read_build_output(
            _lines({"stream": "Step 1/1 : RUN x\n"}, *lines, {"stream": "\x1b[91mthree\n\x1b[0m"}, error),
            _KEY,
            no_claim_to_lose,
        )
    assert str(raised.value) == (
        f"the prepared environment {_KEY} could not be built: returned 7; the build's last output lines:\n"
        + "\n".join([*(f"line {n}" for n in range(11, 30)), "three"])
    )


async def test_a_claim_lost_at_a_step_ends_the_read() -> None:
    async def _lost() -> None:
        raise ClaimLostError("lost")

    with pytest.raises(ClaimLostError):
        await read_build_output(_lines({"stream": "Step 1/1 : FROM x\n"}), _KEY, _lost)


# -- an image used as given ----------------------------------------------------------------


async def test_an_image_definition_is_used_as_given_and_nothing_is_built(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker)
    ready = await _prepare(sandbox, PreparedEnvironment(image="custom:1", home_path="/home/user"))
    assert ready == ReadyEnvironment(mount=None, provider_ref={"image": "custom:1"})
    assert fake_docker.pulled == ["custom:1"]
    assert fake_docker.builds == []
    assert fake_docker.helpers == []


async def test_an_image_definition_absent_under_the_never_pull_policy_is_refused(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker, pull_policy="never")
    with pytest.raises(SandboxError, match="'custom:1' is absent on the engine and pull_policy is 'never'"):
        await _prepare(sandbox, PreparedEnvironment(image="custom:1", home_path="/home/user"))


# -- a base image and its packages built --------------------------------------------------


async def test_a_definition_is_built_over_the_egress_network_and_its_image_returned(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    ready = await _prepare(sandbox, _definition(pip=("six",)))

    [build] = fake_docker.builds
    assert build.params == build_params(_KEY, "tai-sbx-egress")
    assert build.headers == {"content-type": "application/x-tar"}
    assert build.dockerfile == environment_dockerfile(_definition(pip=("six",)), "app")
    assert ready == ReadyEnvironment(mount="/opt/tai-env", provider_ref={"image": "sha256:built-1"})
    assert "tai-sbx-egress" in fake_docker.store_networks


@pytest.mark.parametrize("reported", ["", None], ids=["an-empty-user", "no-user-field"])
async def test_an_environment_on_a_base_image_that_names_no_user_is_built_and_runs_as_root(
    fake_docker: FakeDocker, reported: str | None
) -> None:
    sandbox = docker_sandbox(fake_docker)
    fake_docker.seed_image(_BASE, user=reported)

    ready = await _prepare(sandbox, _definition(pip=("six",)))

    [build] = fake_docker.builds
    assert build.dockerfile.splitlines()[-1] == "USER root"
    assert ready == ReadyEnvironment(mount="/opt/tai-env", provider_ref={"image": "sha256:built-1"})


async def test_a_build_installs_the_filter_first_where_it_is_not_installed(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    await _prepare(sandbox, _definition(pip=("six",)))
    assert fake_docker.helper_scripts[0] == RESOLVERS_SCRIPT
    assert len(fake_docker.helpers) == 2
    assert (await installed_filter(_ENGINE)).installed_reach == reach_in_force()


async def test_the_base_image_and_the_helper_s_are_pulled_before_the_filter_s_lock_is_taken(
    fake_docker: FakeDocker,
) -> None:
    sandbox = docker_sandbox(fake_docker)
    del fake_docker.store_images[NETFILTER_IMAGE]
    held = await installed_filter(_ENGINE)
    async with held.lock:
        building = asyncio.create_task(_prepare(sandbox, _definition(pip=("six",))))
        for _ in range(20):
            await asyncio.sleep(0)
        assert fake_docker.pulled == [_BASE, NETFILTER_IMAGE]
        assert fake_docker.builds == []
    await building
    assert len(fake_docker.builds) == 1


async def test_the_filter_s_lock_is_released_once_the_engine_has_accepted_the_build(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.build_gate = asyncio.Event()
    building = asyncio.create_task(_prepare(sandbox, _definition(pip=("six",))))
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(fake_docker.builds) == 1
    assert not (await installed_filter(_ENGINE)).lock.locked()
    fake_docker.build_gate.set()
    await building


async def test_a_build_reads_the_reach_again_inside_its_hold_and_posts_nothing_on_a_refusal(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    async with held.lock:
        building = asyncio.create_task(_prepare(sandbox, _definition(pip=("six",))))
        for _ in range(20):
            await asyncio.sleep(0)
        put_reach_in_force(
            ReachPolicy(
                allow_list=(ReachEntry("pypi.example", addresses=(), error="pypi.example did not resolve"),),
                engine_hosts=(),
                unread_kinds=(),
            )
        )
    with pytest.raises(SandboxRefusedError, match=r"the network is not available: pypi\.example did not resolve"):
        await building
    assert fake_docker.builds == []


async def test_a_definition_naming_no_package_is_built_under_a_list_that_did_not_build(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    put_reach_in_force(
        ReachPolicy(
            allow_list=(ReachEntry("pypi.example", addresses=(ip_network("192.0.2.7/32"),), error="unread"),),
            engine_hosts=(),
            unread_kinds=(),
        )
    )
    await _prepare(sandbox, _definition())
    assert len(fake_docker.builds) == 1


async def test_a_key_whose_image_stands_is_a_hit_and_builds_nothing(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.store_images[_TAG] = FakeImage("sha256:cached")
    ready = await _prepare(sandbox, _definition(npm=("left-pad",)))
    assert ready == ReadyEnvironment(mount="/opt/tai-env", provider_ref={"image": "sha256:cached"})
    assert fake_docker.builds == []
    assert fake_docker.helpers == []


async def test_a_failed_build_raises_its_last_lines_and_tags_nothing(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.build_answer = lambda dockerfile: [
        {"stream": "Step 1/1 : RUN pip\n"},
        {"stream": "ERROR: no matching distribution\n"},
        {"errorDetail": {"code": 1}, "error": "The command returned a non-zero code: 1"},
    ]
    with pytest.raises(
        SandboxError, match=r"(?s)non-zero code: 1; the build's last output lines:\n.*no matching distribution"
    ):
        await _prepare(sandbox, _definition(pip=("nosuch",)))
    assert _TAG not in fake_docker.store_images
    assert fake_docker.builds[0].closed


async def test_a_build_whose_output_ends_with_no_image_tagged_raises(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.build_tags = False
    with pytest.raises(SandboxError, match=f"ended with no image tagged {_TAG}"):
        await _prepare(sandbox, _definition(pip=("six",)))


async def test_a_build_cancelled_while_it_streams_closes_its_connection(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.build_gate = asyncio.Event()
    building = asyncio.create_task(_prepare(sandbox, _definition(pip=("six",))))
    for _ in range(50):
        await asyncio.sleep(0)
    building.cancel()
    with pytest.raises(asyncio.CancelledError):
        await building
    assert fake_docker.builds[0].closed
    assert _TAG not in fake_docker.store_images


async def test_a_claim_lost_during_the_build_ends_it(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)

    async def _lost() -> None:
        raise ClaimLostError("the claim of the prepare was lost at its renewal")

    with pytest.raises(ClaimLostError):
        await sandbox._prepare_environment(_definition(pip=("six",)), _KEY, _lost, isolation="container")
    assert fake_docker.builds[0].closed
    assert not fake_docker.builds[0].read


async def test_an_engine_gone_while_the_build_streams_is_the_engine_unreachable(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)

    def _dropped(dockerfile: str) -> list[dict[str, Any]]:
        raise aiohttp.ClientPayloadError("Response payload is not completed")

    fake_docker.build_answer = _dropped
    with pytest.raises(SandboxError, match="cannot reach the Docker engine"):
        await _prepare(sandbox, _definition(pip=("six",)))
    assert (await installed_filter(_ENGINE)).installed_reach is None


async def test_an_engine_refusing_the_base_image_s_inspect_is_its_error(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)

    async def _refused(name: str) -> dict[str, Any]:
        raise DockerError(500, "image store unavailable")

    monkeypatch.setattr(fake_docker.images, "inspect", _refused)
    with pytest.raises(SandboxError, match=r"docker engine error \[500\]: image store unavailable"):
        await _prepare(sandbox, _definition(pip=("six",)))
    assert fake_docker.builds == []


# -- the session on the environment ------------------------------------------------------


async def test_a_session_on_a_prepared_environment_runs_its_built_image(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    ref = await sandbox.prepare_environment(_definition(pip=("six",)))
    await sandbox.create_session(session_spec(image=None, prepared_environment=ref))
    [container] = fake_docker.store_containers
    assert container.config["Image"] == "sha256:built-1"


async def test_a_session_on_an_environment_whose_image_was_pruned_runs_the_image_built_again(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    definition = _definition(pip=("six",))
    await sandbox.prepare_environment(definition)
    del fake_docker.store_images[environment_tag(definition.cache_key)]
    ref = await sandbox.prepare_environment(definition)
    await sandbox.create_session(session_spec(image=None, prepared_environment=ref))
    [container] = fake_docker.store_containers
    assert container.config["Image"] == "sha256:built-2"


async def test_an_environment_that_is_an_image_of_its_own_is_pulled_again_once_pruned(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    definition = PreparedEnvironment(image="custom:1", home_path="/home/user")
    await sandbox.prepare_environment(definition)
    del fake_docker.store_images["custom:1"]
    await sandbox.prepare_environment(definition)
    assert "custom:1" in fake_docker.store_images


# -- the removal and the listing ---------------------------------------------------------


async def test_the_removal_deletes_the_key_s_tag(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.store_images[_TAG] = FakeImage("sha256:cached")
    await sandbox._remove_environment(_KEY)
    assert fake_docker.deleted_images == [_TAG]


async def test_the_removal_of_a_key_no_build_tagged_is_done_and_touches_nothing(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    await _prepare(sandbox, PreparedEnvironment(image="custom:1", home_path="/home/user"))
    await sandbox._remove_environment(_KEY)
    assert fake_docker.deleted_images == []
    assert "custom:1" in fake_docker.store_images


async def test_the_removal_raises_an_engine_refusal_other_than_a_tag_gone(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)

    async def _in_use(name: str, **_: Any) -> list[dict[str, Any]]:
        raise DockerError(409, "image is being used by a stopped container")

    monkeypatch.setattr(fake_docker.images, "delete", _in_use)
    with pytest.raises(SandboxError, match=r"\[409\]: image is being used"):
        await sandbox._remove_environment(_KEY)


async def test_the_listing_names_each_built_environment_image_by_its_key(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    ref = await sandbox.prepare_environment(_definition(pip=("six",)))
    fake_docker.store_images["tai-env:other"] = FakeImage("sha256:other")
    fake_docker.store_images["custom:1"] = FakeImage(
        "sha256:custom", labels={"tai42.sandbox": "1", "tai42.sandbox.environment": "sha256:" + "b" * 64}
    )
    await sandbox.create_session(session_spec(image=None, prepared_environment=ref))
    listed = await sandbox._list_objects()
    assert [obj for obj in listed if isinstance(obj, ListedEnvironment)] == [ListedEnvironment(cache_key=ref.cache_key)]
    assert len(listed) == 2
