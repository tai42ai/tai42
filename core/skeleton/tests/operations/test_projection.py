"""Tool projection: api_tools filtering, the two exclusion tiers, the
destructive gate/hint, the both-edges reload gate, and the exposure-tier
fail-safe."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.manifest import ApiToolsConfig

from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.manifest.curated_operation import CuratedOperation, KeptOut
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.projection import (
    curated_operation,
    is_tier2,
    project_operations,
    refuse_curation_naming_no_face,
)
from tai42_skeleton.operations.registry import OperationRegistry

from .._fakes.projected_tools import ProjectedToolsRecorder
from .._fakes.served_routes import routes_serving, routes_serving_every_operation_of
from .._operation_faces import faced_operation
from ._hardcode_blocked import hardcode_blocked


def _reg_with(*ops) -> OperationRegistry:
    reg = OperationRegistry()
    for name, kwargs in ops:

        @operation(name=name, summary="s", tags=["t"], registry=reg, **kwargs)
        async def _op(_name=name, **_):
            return {"op": _name}

    return reg


def _project(reg, config, routes=None):
    app = SimpleNamespace(tools=ProjectedToolsRecorder())
    served = routes if routes is not None else routes_serving_every_operation_of(reg)
    names = project_operations(app, config, registry=reg, routes=served)
    return app, names


def test_disabled_projects_nothing():
    reg = _reg_with(("alpha", {}))
    app, names = _project(reg, ApiToolsConfig(enabled=False))
    assert names == []
    assert app.tools.registered == {}


def test_default_in_projects_normal_ops():
    reg = _reg_with(("alpha", {}), ("beta", {}))
    app, names = _project(reg, ApiToolsConfig())
    assert set(names) == {"alpha", "beta"}
    assert app.tools.registered["alpha"]["force"] is True


def test_exclude_suppresses_op():
    reg = _reg_with(("alpha", {}), ("beta", {}))
    _, names = _project(reg, ApiToolsConfig(exclude=["beta"]))
    assert names == ["alpha"]


def test_include_of_unknown_op_raises_loudly():
    reg = _reg_with(("alpha", {}))
    with pytest.raises(ValueError, match=r"^api_tools\.include\.0: no operation face has this name"):
        _project(reg, ApiToolsConfig(include=["ghost"]))


def test_exclude_of_unknown_op_raises_loudly():
    reg = _reg_with(("alpha", {}))
    with pytest.raises(ValueError, match=r"^api_tools\.exclude\.0: no operation face has this name"):
        _project(reg, ApiToolsConfig(exclude=["ghost"]))


def test_disabled_include_of_unknown_op_raises_loudly():
    reg = _reg_with(("alpha", {}))
    with pytest.raises(ValueError, match=r"^api_tools\.include\.0: no operation face has this name"):
        _project(reg, ApiToolsConfig(enabled=False, include=["ghost"]))


def test_disabled_exclude_of_unknown_op_raises_loudly():
    reg = _reg_with(("alpha", {}))
    with pytest.raises(ValueError, match=r"^api_tools\.exclude\.0: no operation face has this name"):
        _project(reg, ApiToolsConfig(enabled=False, exclude=["ghost"]))


def test_the_curation_rule_refuses_an_include_naming_no_face():
    expected = "api_tools.include.0: no operation face has this name; the operations' faces are ['alpha', 'beta']"
    with pytest.raises(ValueError, match=rf"^{re.escape(expected)}$"):
        refuse_curation_naming_no_face(ApiToolsConfig(include=["ghost", "alpha"]), frozenset({"beta", "alpha"}))


def test_the_curation_rule_refuses_an_exclude_naming_no_face():
    expected = "api_tools.exclude.0: no operation face has this name; the operations' faces are ['alpha']"
    with pytest.raises(ValueError, match=rf"^{re.escape(expected)}$"):
        refuse_curation_naming_no_face(ApiToolsConfig(exclude=["ghost"]), frozenset({"alpha"}))


def test_the_curation_rule_names_the_include_first_when_both_name_no_face():
    with pytest.raises(ValueError, match=r"^api_tools\.include\.0: no operation face has this name"):
        refuse_curation_naming_no_face(ApiToolsConfig(include=["ghost_in"], exclude=["ghost_ex"]), frozenset({"alpha"}))


def test_the_curation_rule_passes_a_curation_naming_known_faces():
    refuse_curation_naming_no_face(ApiToolsConfig(include=["alpha"], exclude=["beta"]), frozenset({"alpha", "beta"}))


@pytest.mark.parametrize(
    "config",
    [
        ApiToolsConfig(),
        ApiToolsConfig(include=["mint"], exclude=["alpha"]),
        ApiToolsConfig(include=["wipe"], expose_destructive=False),
        ApiToolsConfig(expose_destructive=False),
        ApiToolsConfig(include=["meta"], enabled=False),
    ],
)
def test_the_faces_that_may_be_projected_are_the_ones_projected_where_every_route_is_served(config: ApiToolsConfig):
    reg = _reg_with(
        ("alpha", {}),
        ("wipe", {"destructive": True}),
        ("mint", {"authority_changing": True}),
        ("meta", {"meta_executor": True}),
    )
    _, names = _project(reg, config)
    assert sorted(names) == sorted(
        name for name in reg.face_names() if curated_operation(name, config, reg) == CuratedOperation()
    )


@pytest.mark.parametrize(
    ("name", "config", "kept_out"),
    [
        ("alpha", ApiToolsConfig(), None),
        ("mint", ApiToolsConfig(include=["mint"]), None),
        ("wipe", ApiToolsConfig(include=["wipe"], expose_destructive=False), None),
        (
            "alpha",
            ApiToolsConfig(exclude=["alpha"]),
            KeptOut("the tool is on the exclude list of api_tools", "take it off that list"),
        ),
        (
            "alpha",
            ApiToolsConfig(enabled=False, include=["alpha"]),
            KeptOut("the tool is an operation's and api_tools.enabled is false", "set api_tools.enabled to true"),
        ),
        (
            "mint",
            ApiToolsConfig(),
            KeptOut(
                "the tool is authority-changing (tier 2) and is off the default surface", "add it to api_tools.include"
            ),
        ),
        (
            "wipe",
            ApiToolsConfig(expose_destructive=False),
            KeptOut(
                "the tool is destructive and api_tools.expose_destructive is false",
                "set api_tools.expose_destructive to true, add it to api_tools.include",
            ),
        ),
        (
            "meta",
            ApiToolsConfig(include=["meta"]),
            KeptOut("the tool is a hardcode-blocked meta-executor (tier 1)", None),
        ),
    ],
)
def test_what_a_curation_makes_of_an_operation(name: str, config: ApiToolsConfig, kept_out: KeptOut | None):
    reg = _reg_with(
        ("alpha", {}),
        ("wipe", {"destructive": True}),
        ("mint", {"authority_changing": True}),
        ("meta", {"meta_executor": True}),
    )
    assert curated_operation(name, config, reg) == CuratedOperation(kept_out)


def test_a_name_no_operation_has_is_none_under_every_curation():
    assert curated_operation("ghost", ApiToolsConfig(enabled=False), _reg_with(("alpha", {}))) is None


def test_tier1_meta_executor_never_projected_even_when_included():
    reg = _reg_with(("run_tool", {}), ("alpha", {"meta_executor": True}))
    _, names = _project(reg, ApiToolsConfig(include=["run_tool", "alpha"]))
    assert names == []
    assert hardcode_blocked(faced_operation(reg, "run_tool"), reg)
    assert hardcode_blocked(faced_operation(reg, "alpha"), reg)


def test_tier2_default_excluded_but_includable():
    reg = _reg_with(("update_manifest", {"authority_changing": True}))
    _, names = _project(reg, ApiToolsConfig())
    assert names == []
    _, names = _project(reg, ApiToolsConfig(include=["update_manifest"]))
    assert names == ["update_manifest"]


def test_tier2_by_the_access_control_tag_with_no_route_attached():
    reg = OperationRegistry()

    @operation(name="mint_key", summary="s", tags=["access-control"], registry=reg)
    async def mint_key():
        return {}

    meta = operation_metadata_of(mint_key)
    assert meta.route_template is None
    assert is_tier2(meta)
    _, names = _project(reg, ApiToolsConfig())
    assert names == []
    _, names = _project(reg, ApiToolsConfig(include=["mint_key"]))
    assert names == ["mint_key"]


def test_an_operation_whose_route_the_build_does_not_serve_is_not_projected(caplog):
    reg = _reg_with(("alpha", {}), ("beta", {}))
    with caplog.at_level(logging.INFO, logger="tai42_skeleton.operations.projection"):
        _, names = _project(reg, ApiToolsConfig(), routes=routes_serving(faced_operation(reg, "alpha")))
    assert names == ["alpha"]
    assert any("'beta'" in m and "its route is not served" in m for m in caplog.messages)


def test_an_include_naming_an_operation_whose_route_is_not_served_is_skipped_with_a_warning(caplog):
    reg = _reg_with(("alpha", {}), ("beta", {}))
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.operations.projection"):
        _, names = _project(reg, ApiToolsConfig(include=["beta"]), routes=routes_serving(faced_operation(reg, "alpha")))
    assert names == ["alpha"]
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("'beta'" in m and "api_tools.include" in m and "its route is not served" in m for m in warned)


def test_a_route_attached_in_an_earlier_generation_and_not_served_now_is_not_projected():
    reg = _reg_with(("alpha", {}))
    routes_serving(faced_operation(reg, "alpha"))
    assert faced_operation(reg, "alpha").route_template is not None
    _, names = _project(reg, ApiToolsConfig(), routes=routes_serving())
    assert names == []


def test_the_projection_records_the_faces_it_projected_and_no_other():
    reg = _reg_with(("alpha", {}), ("beta", {}), ("gamma", {}))
    _project(reg, ApiToolsConfig(exclude=["gamma"]), routes=routes_serving(faced_operation(reg, "alpha")))
    assert reg.projected_face("alpha") is faced_operation(reg, "alpha")
    assert reg.projected_face("beta") is None
    assert reg.projected_face("gamma") is None

    _project(reg, ApiToolsConfig(enabled=False))
    assert reg.projected_face("alpha") is None


def test_destructive_hint_annotation_and_expose_gate():
    reg = _reg_with(("wipe", {"destructive": True}))
    app, names = _project(reg, ApiToolsConfig())
    assert names == ["wipe"]
    assert app.tools.registered["wipe"]["annotations"].destructiveHint is True

    _, names = _project(reg, ApiToolsConfig(expose_destructive=False))
    assert names == []


def test_destructive_included_explicitly_overrides_expose_gate():
    reg = _reg_with(("wipe", {"destructive": True}))
    _, names = _project(reg, ApiToolsConfig(expose_destructive=False, include=["wipe"]))
    assert names == ["wipe"]


def test_projected_tool_reload_gate_raises_toolerror():
    reg = _reg_with(("reloady", {"reload_gated": True}))
    app, _ = _project(reg, ApiToolsConfig())
    wrapper = app.tools.registered["reloady"]["function"]

    async def run():
        async with reload_gate.driving():
            with pytest.raises(ToolError):
                await wrapper()

    asyncio.run(run())


def test_projected_tool_maps_operation_error_to_toolerror():
    reg = OperationRegistry()

    @operation(name="boom", summary="s", tags=["t"], errors=[ConflictError], registry=reg)
    async def boom():
        raise ConflictError("nope")

    app, _ = _project(reg, ApiToolsConfig())
    wrapper = app.tools.registered["boom"]["function"]
    with pytest.raises(ToolError, match="nope"):
        asyncio.run(wrapper())


def test_boot_projection_is_one_to_one_over_every_eligible_op():
    """Spec↔tools parity precursor (the live-stack version runs in ``test_projection_live``): over the
    FULL registry a real boot populates, every projection-eligible operation maps to
    exactly ONE projected tool — no op yields two tools, no eligible op is missing —
    and tier-1 (``run_tool`` + any meta-executor) never projects even when every op
    is explicitly included."""
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest
    from tai42_skeleton.operations.registry import operation_registry

    async def run():
        async with app.app_context(Manifest.model_validate({"api_tools": {"enabled": True}})):
            reg = operation_registry
            ops = reg.all()
            # Maximal config — include EVERY op + expose destructive — so the eligible
            # set is exactly "all ops that are not tier-1" (tier-2 becomes includable,
            # destructive is exposed).
            fake = SimpleNamespace(tools=ProjectedToolsRecorder())
            faces = sorted(op.face_name for op in ops)
            projected = project_operations(fake, ApiToolsConfig(include=faces, expose_destructive=True), registry=reg)
            eligible = sorted(op.face_name for op in ops if not hardcode_blocked(op, reg))

            assert sorted(projected) == eligible  # no eligible op missing
            assert len(projected) == len(set(projected))  # no op yields two tools
            assert len(fake.tools.registered) == len(projected)  # one registration per projected op

            tier1 = {op.name for op in ops if hardcode_blocked(op, reg)}
            assert "run_tool" in tier1  # the named meta-executor
            assert "submit_run" in tier1  # the flagged meta-executor
            assert not (tier1 & set(projected))  # tier-1 blocked even when included

    asyncio.run(run())


def test_exposure_tier_fail_safe_predicates_match_projection():
    """Every op the tier predicates flag is off the default surface; a normal op
    is projected. A predicate-matching op that were absent from its tier would be
    projected default-in — this asserts the projection honors the predicates."""
    reg = _reg_with(
        ("normal", {}),
        ("meta", {"meta_executor": True}),
        ("authority", {"authority_changing": True}),
    )
    _, names = _project(reg, ApiToolsConfig())
    for op in reg.all():
        if hardcode_blocked(op, reg) or is_tier2(op):
            assert op.name not in names, f"{op.name} matched a tier predicate but was projected default-in"
        else:
            assert op.name in names


def _reg_with_a_face() -> OperationRegistry:
    reg = OperationRegistry()

    @operation(summary="s", tags=["t"], tool_name="send", registry=reg)
    async def send_message(target: str, text: str | None = None) -> dict:
        """Send a message."""
        return {"target": target, "text": text}

    return reg


def test_an_operation_declaring_a_tool_name_projects_under_it_with_its_own_arguments():
    app, names = _project(_reg_with_a_face(), ApiToolsConfig())
    assert names == ["send"]
    assert set(app.tools.registered) == {"send"}
    face = app.tools.registered["send"]["function"]
    assert face.__name__ == "send"
    assert list(inspect.signature(face).parameters) == ["target", "text"]
    assert asyncio.run(face(target="a", text="hi")) == {"target": "a", "text": "hi"}


def test_an_operation_declaring_no_tool_name_projects_under_its_own_name():
    app, names = _project(_reg_with(("alpha", {})), ApiToolsConfig())
    assert names == ["alpha"]
    assert app.tools.registered["alpha"]["function"].__name__ == "alpha"


def test_an_exclude_naming_the_declared_face_drops_that_face():
    _, names = _project(_reg_with_a_face(), ApiToolsConfig(exclude=["send"]))
    assert names == []


def test_an_exclude_names_a_face_and_an_operation_name_behind_one_is_no_face():
    with pytest.raises(ValueError, match=r"^api_tools\.exclude\.0: no operation face has this name"):
        _project(_reg_with_a_face(), ApiToolsConfig(exclude=["send_message"]))


def test_an_include_names_a_face_and_an_operation_name_behind_one_is_no_face():
    _, names = _project(_reg_with_a_face(), ApiToolsConfig(include=["send"]))
    assert names == ["send"]
    with pytest.raises(ValueError, match=r"^api_tools\.include\.0: no operation face has this name"):
        _project(_reg_with_a_face(), ApiToolsConfig(include=["send_message"]))


def test_the_input_route_s_operation_is_listed_as_session_input_alone():
    """The deployment's tool listing holds ``session_input`` once — the face of ``send_session_input``, with the
    operation's own arguments — beside the builtin read ``session_wait``, and no tool under the operation's name."""
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {
            "api_tools": {"enabled": True},
            "tools": [{"title": "builtin-sessions", "module": "tai42_skeleton.tools.builtin.sessions"}],
        }
    )

    async def run():
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            listed = sorted(name for name in tools if "session_input" in name or name == "session_wait")
            assert listed == ["session_input", "session_wait"]
            assert sorted(tools["session_input"].parameters["properties"]) == ["attachments", "session_id", "text"]

    asyncio.run(run())
