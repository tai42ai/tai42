"""Tests for the hooks contract models.

Pins the ``TopicVerifierBinding`` shape a hooks manager persists per topic: a
required ``verifier`` name, an optional ``config`` defaulting to ``{}``, frozen
after construction, and a loud rejection of a wrong shape.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_contract.hooks import HookRegister, HookSubject, TopicVerifierBinding
from tai42_contract.template import TemplatedText


def _valid_register(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "name": "on-event",
        "topic": "events",
        "target_kind": "tool",
        "target_name": "notify",
        "runs_as": "k-fire",
    }
    body.update(overrides)
    return body


def test_binding_defaults_config_to_empty_dict():
    binding = TopicVerifierBinding(verifier="github")
    assert binding.verifier == "github"
    assert binding.config == {}


def test_binding_round_trips_through_json():
    binding = TopicVerifierBinding(verifier="shared_secret", config={"secret_env": "WH"})
    assert TopicVerifierBinding.model_validate_json(binding.model_dump_json()) == binding


def test_binding_is_frozen():
    binding = TopicVerifierBinding(verifier="github")
    with pytest.raises(ValidationError):
        binding.verifier = "other"  # type: ignore[misc]


def test_binding_rejects_missing_verifier():
    with pytest.raises(ValidationError):
        TopicVerifierBinding.model_validate({"config": {}})


def test_binding_rejects_empty_verifier():
    # ``verifier`` carries ``min_length=1``, so an empty name is rejected at the
    # model — every store/read path that validates a binding enforces this.
    with pytest.raises(ValidationError):
        TopicVerifierBinding(verifier="")
    with pytest.raises(ValidationError):
        TopicVerifierBinding.model_validate({"verifier": "", "config": {}})


def test_binding_rejects_non_dict_config():
    with pytest.raises(ValidationError):
        TopicVerifierBinding.model_validate({"verifier": "github", "config": "nope"})


@pytest.mark.parametrize("value", ["events", "on-event", "hook_42", "t1", "a", "0abc"])
def test_register_accepts_url_safe_name_and_topic(value: str):
    # A single lowercase URL path segment (letters/digits leading, then ``-``/``_``)
    # is the routable shape, so it is accepted for both name and topic.
    assert HookRegister.model_validate(_valid_register(name=value)).name == value
    assert HookRegister.model_validate(_valid_register(topic=value)).topic == value


@pytest.mark.parametrize("field", ["name", "topic"])
@pytest.mark.parametrize(
    "value",
    [
        "a/b",  # the path separator: a topic with ``/`` never routes via the webhook URL
        "events/",  # trailing separator
        "Events",  # uppercase is outside the segment charset
        "on event",  # whitespace
        "topic.name",  # dot
        "café",  # non-ascii
        "-lead",  # must lead with a letter or digit
        "_lead",  # must lead with a letter or digit
        "good\n",  # a trailing newline cannot slip past the ``\Z`` anchor
    ],
)
def test_register_rejects_bad_charset_and_names_the_rule(field: str, value: str):
    with pytest.raises(ValidationError) as excinfo:
        HookRegister.model_validate(_valid_register(**{field: value}))
    message = str(excinfo.value)
    # The 400 the router/operation surfaces wraps this message, so the rule is named
    # to the caller: the failing field, the offending value, and the pattern.
    assert field in message
    assert "one lowercase URL path segment" in message


def test_stored_params_inherit_the_charset_rule():
    # ``HookParams`` (the persisted shape, incl. the backup-restore path) subclasses
    # ``HookRegister``, so a restore of a record with an unroutable topic is rejected
    # at the model just like a fresh registration.
    from tai42_contract.hooks import HookParams

    with pytest.raises(ValidationError):
        HookParams.model_validate(_valid_register(topic="a/b", runs_as_fingerprint="fp-fire"))


def test_stored_params_carry_the_fingerprint_exactly_where_the_key_is():
    from tai42_contract.hooks import HookParams

    with pytest.raises(ValidationError, match="present exactly where runs_as is"):
        HookParams.model_validate(_valid_register(owner="alice"))
    with pytest.raises(ValidationError, match="present exactly where runs_as is"):
        HookParams.model_validate(_valid_register(owner="alice", runs_as=None, runs_as_fingerprint="fp-fire"))
    keyless = HookParams.model_validate(_valid_register(owner="alice", runs_as=None))
    assert keyless.runs_as is None
    assert keyless.runs_as_fingerprint is None


def test_register_defaults_subject_to_none():
    # A hook with no Subject group carries no ambient state context at the fire.
    assert HookRegister.model_validate(_valid_register()).subject is None


def test_register_accepts_a_subject_group():
    reg = HookRegister.model_validate(
        _valid_register(
            subject={
                "target_kind": "tool",
                "target_name": "assistant",
                "kind": "thread",
                "key_expr": {"content": ".id"},
            }
        )
    )
    assert reg.subject is not None
    assert reg.subject.key_expr == TemplatedText(content=".id")


def test_register_accepts_a_subject_key_expr_by_id():
    reg = HookRegister.model_validate(
        _valid_register(
            subject={
                "target_kind": "tool",
                "target_name": "assistant",
                "kind": "thread",
                "key_expr": {"id": "hook-key", "kwargs": {"field": "id"}},
            }
        )
    )
    assert reg.subject is not None
    assert reg.subject.key_expr == TemplatedText(id="hook-key", kwargs={"field": "id"})


def test_hook_subject_is_frozen_and_validates_its_shape():
    subject = HookSubject(
        target_kind="tool", target_name="assistant", kind="person", key_expr=TemplatedText(content=".actor")
    )
    with pytest.raises(ValidationError):
        subject.kind = "other"  # type: ignore[misc]
    # A key_expr that is not a templated text, a bad kind charset, and an extra key are each refused.
    with pytest.raises(ValidationError):
        HookSubject(target_kind="tool", target_name="assistant", kind="person", key_expr=".actor")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        HookSubject(
            target_kind="tool", target_name="assistant", kind="Person", key_expr=TemplatedText(content=".actor")
        )
    with pytest.raises(ValidationError):
        HookSubject.model_validate(
            {"target_kind": "tool", "target_name": "a", "kind": "person", "key_expr": {"content": ".x"}, "bogus": 1}
        )


def test_hook_subject_accepts_a_session_scope():
    subject = HookSubject(
        target_kind="session", target_name="s-1", kind="person", key_expr=TemplatedText(content=".actor")
    )
    assert subject.target_kind == "session"


def test_a_state_subject_scope_accepts_a_session_target():
    from tai42_contract.states import StateSubject, SubjectCandidates

    assert StateSubject(target_kind="session", target_name="s-1", kind="person", key="p").target_kind == "session"
    assert SubjectCandidates(target_kind="session", target_name="s-1").target_kind == "session"


def test_stored_params_name_their_owner_and_start_private_and_enabled():
    from tai42_contract.hooks import HOOK_KIND, HookParams

    with pytest.raises(ValidationError, match="a record of kind hook has no owner"):
        HookParams.model_validate(_valid_register(runs_as=None))
    params = HookParams.model_validate(_valid_register(owner="alice", runs_as=None))
    assert (params.owner, params.visibility, params.enabled, params.shared_with) == ("alice", "private", True, None)
    assert HookParams.ownership_kind is HOOK_KIND


_INPUT: dict[str, object] = {"text": "a delivery came", "attachments": ["m-1"]}


@pytest.mark.parametrize("kind", ["session", "agent"])
def test_register_names_a_session_or_agent_target_with_an_optional_input(kind: str):
    reg = HookRegister.model_validate(
        _valid_register(target_kind=kind, target_name="s-1", input=_INPUT, start_expr={"content": ".payload"})
    )
    assert (reg.target_kind, reg.target_name) == (kind, "s-1")
    assert reg.input is not None
    assert reg.input.attachments == ["m-1"]
    assert HookRegister.model_validate(_valid_register(target_kind=kind, target_name="s-1")).input is None


@pytest.mark.parametrize("kind", ["tool", "session", "agent"])
def test_stored_params_read_back_on_each_target_kind(kind: str):
    from tai42_contract.hooks import HookParams

    params = HookParams.model_validate(
        _valid_register(owner="alice", runs_as=None, target_kind=kind, target_name="t-1")
    )
    assert (params.target_kind, params.target_name) == (kind, "t-1")
    assert HookParams.model_validate(params.model_dump(mode="json")) == params


@pytest.mark.parametrize(
    ("members", "named"),
    [
        ({"cancel_expr": {"content": "null"}}, "cancel_expr"),
        ({"resume_expr": {"content": "null"}}, "resume_expr"),
        ({"extras_expr": {"content": "{}"}}, "extras_expr"),
        ({"tool_kwargs": {"text": "hi"}}, "tool_kwargs"),
        ({"extras_expr": {"content": "{}"}, "tool_kwargs": {"text": "hi"}}, "extras_expr and tool_kwargs"),
    ],
)
@pytest.mark.parametrize("kind", ["session", "agent"])
def test_register_refuses_a_tool_targets_member_on_a_session_or_agent(
    kind: str, members: dict[str, object], named: str
):
    noun = {"session": "a session", "agent": "an agent"}[kind]
    with pytest.raises(
        ValidationError, match=f"hook on-event targets {noun}; {named} can only shape a tool target's run"
    ):
        HookRegister.model_validate(_valid_register(target_kind=kind, target_name="s-1", **members))


def test_register_refuses_an_input_on_a_tool_target():
    with pytest.raises(ValidationError, match="hook on-event targets a tool; input can only be a session's"):
        HookRegister.model_validate(_valid_register(input=_INPUT))


def test_the_target_takes_the_place_of_the_tool():
    from tai42_contract.hooks import HookParams

    for model in (HookRegister, HookParams):
        fields = set(model.model_fields)
        assert {"target_kind", "target_name", "input"} <= fields
        assert "tool" not in fields


def test_register_carries_the_hooks_own_attempts_and_none_unset():
    assert HookRegister.model_validate(_valid_register()).run_max_attempts is None
    assert HookRegister.model_validate(_valid_register(run_max_attempts=1)).run_max_attempts == 1


def test_register_refuses_fewer_than_one_attempt():
    with pytest.raises(ValidationError, match="run_max_attempts"):
        HookRegister.model_validate(_valid_register(run_max_attempts=0))
