"""Proofs of the classifier factory against the real ``langchain_typesafe`` package.

These tests run only where the ``typesafe`` extra is installed. They prove that
LangChain's ``Question`` union accepts the kit questions' JSON dump and rejects a malformed
one, that the vendor constructor rejects an unknown keyword, that the factory's
composition round-trips through both ``invoke`` and ``ainvoke`` against an injected
mock transport and re-coerces the score legend to integer keys, and that an
unsupported root state raises the vendor's ``TypeError`` at call time.
"""

import asyncio

import pytest
from langchain_core.decisions import Question
from pydantic import TypeAdapter, ValidationError

from tai42_kit.llm import classifier
from tai42_kit.llm.classifier import (
    ChoiceAnswer,
    ClassifyRequest,
    ClassifyResponse,
    NoulQuestion,
    ScoreAnswer,
    get_classifier,
)

from .typesafe_vendor_stub import sample_classify_request, vendor_clients

# ``TypeSafeClassifier`` is marked ``@beta`` by the vendor and warns on construction;
# these tests build it on purpose, so that warning is not an error here.
pytestmark = pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning")


def test_question_union_accepts_kit_dumps_and_rejects_malformed():
    adapter: TypeAdapter[dict[str, Question]] = TypeAdapter(dict[str, Question])
    dumped = {
        name: question.model_dump(mode="json", exclude_none=True)
        for name, question in sample_classify_request().questions.items()
    }

    validated = adapter.validate_python(dumped)
    assert {name: type(question).__name__ for name, question in validated.items()} == {
        "flag": "Noul",
        "lane": "Choice",
        "severity": "Score",
    }

    # A score with a single level violates the union's ``min_length=2`` rubric and
    # surfaces loudly rather than being silently accepted.
    with pytest.raises(ValidationError):
        adapter.validate_python({"bad": {"type": "score", "instructions": "x", "criteria": ["only-one"]}})


def test_vendor_constructor_rejects_unknown_keyword():
    # The vendor ctor is ``extra="forbid"``: a key outside its declared fields is refused at
    # construction, and the factory's refusal names the setting and holds no value.
    classifier._cached_classifier.cache_clear()
    with pytest.raises(ValueError, match=r"^typesafe: not_a_field: Extra inputs are not permitted$"):
        get_classifier("typesafe", api_key="sk-test", not_a_field="x")


def test_composition_round_trips_through_invoke_and_ainvoke(noop_monitoring):
    classifier._cached_classifier.cache_clear()
    built = get_classifier("typesafe", api_key="sk-test", **vendor_clients())

    for response in (built.invoke(sample_classify_request()), asyncio.run(built.ainvoke(sample_classify_request()))):
        assert isinstance(response, ClassifyResponse)
        assert response.model == "jev-latest"
        assert response.answers["flag"].type == "noul"
        lane = response.answers["lane"]
        assert isinstance(lane, ChoiceAnswer)
        assert lane.choice == "events"
        severity = response.answers["severity"]
        assert isinstance(severity, ScoreAnswer)
        assert all(isinstance(level, int) for level in severity.legend)
        assert severity.legend == {0: "low", 1: "medium", 2: "high"}
        assert response.usage.input_tokens == 7
        assert response.request_id == "req-vendor"


def test_unsupported_root_state_raises_vendor_type_error(noop_monitoring):
    classifier._cached_classifier.cache_clear()
    built = get_classifier("typesafe", api_key="sk-test", **vendor_clients())

    # The kit contract's ``state`` is any JSON value; the vendor rejects a bare
    # scalar root, and that ``TypeError`` propagates unchanged through the factory.
    with pytest.raises(TypeError):
        built.invoke(ClassifyRequest(state=42, questions={"flag": NoulQuestion(instructions="Is this an alert?")}))
