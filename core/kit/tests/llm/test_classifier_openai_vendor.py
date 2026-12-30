"""Proofs of the classifier factory against the real ``langchain_openai`` decision model.

An injected mock transport answers ``POST /decisions``; the factory's composition round-trips
through ``invoke`` and ``ainvoke``, and the connection names every setting that moves a call.
"""

import asyncio
import json
from typing import Any

import httpx
import pytest

from tai42_kit.llm import classifier
from tai42_kit.llm.call_settings import settings_for_call
from tai42_kit.llm.classifier import (
    ChoiceAnswer,
    ClassifyResponse,
    ClassifyUsage,
    NoulAnswer,
    ScoreAnswer,
    classifier_build,
    get_classifier,
)
from tai42_kit.llm.settings import ClassifierSettings

from .typesafe_vendor_stub import sample_classify_request

# The vendor marks its classifier ``@beta``, which warns on construction.
pytestmark = pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning")

_ANSWERS: dict[str, dict[str, Any]] = {
    "predicate": {"probability": 0.75},
    "choice": {
        "choice": "events",
        "probabilities": [{"value": "events", "probability": 0.9}, {"value": "status", "probability": 0.1}],
        "confidence": 0.9,
    },
    "score": {
        "score": 1.2,
        "probabilities": [
            {"value": 0, "probability": 0.1},
            {"value": 1, "probability": 0.6},
            {"value": 2, "probability": 0.3},
        ],
        "confidence": 0.8,
    },
}


def _reply(request: httpx.Request) -> httpx.Response:
    assert (request.method, request.url.path) == ("POST", "/v1/decisions")
    payload = json.loads(request.content)
    body = {
        "model": payload["model"],
        "answers": [{"name": q["name"], "type": q["type"], **_ANSWERS[q["type"]]} for q in payload["questions"]],
        "usage": {"input_tokens": 7, "output_tokens": 11, "total_tokens": 18},
    }
    return httpx.Response(200, json=body, headers={"x-request-id": "req-vendor"})


def test_composition_round_trips_through_invoke_and_ainvoke(noop_monitoring):
    classifier._cached_classifier.cache_clear()
    transport = httpx.MockTransport(_reply)
    built = get_classifier(
        "openai",
        model="m",
        api_key="sk-test",
        base_url="http://provider.invalid/v1",
        http_client=httpx.Client(transport=transport),
        http_async_client=httpx.AsyncClient(transport=transport),
    )

    for response in (built.invoke(sample_classify_request()), asyncio.run(built.ainvoke(sample_classify_request()))):
        assert response == ClassifyResponse(
            model="m",
            answers={
                "flag": NoulAnswer(type="noul", noul=0.75),
                "lane": ChoiceAnswer(
                    type="choice", choice="events", probabilities={"events": 0.9, "status": 0.1}, confidence=0.9
                ),
                "severity": ScoreAnswer(
                    type="score",
                    score=1.2,
                    legend={0: "low", 1: "medium", 2: "high"},
                    probabilities={0: 0.1, 1: 0.6, 2: 0.3},
                    confidence=0.8,
                ),
            },
            usage=ClassifyUsage(input_tokens=7, output_tokens=11),
            request_id="req-vendor",
        )


def test_a_client_the_library_refuses_is_refused_at_the_build_naming_the_setting():
    given = settings_for_call("openai", ClassifierSettings(model="m"), {"http_client": 1})
    with pytest.raises(ValueError, match=r"^openai: http_client: its value is refused$"):
        get_classifier("openai", **given)


def test_connection_names():
    connection = classifier_build("openai").connection()
    assert connection.channel == {"base_url", "http_client", "http_async_client"}
    assert connection.key == {"api_key"}
