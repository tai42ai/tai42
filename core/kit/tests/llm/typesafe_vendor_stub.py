"""The classifier vendor's endpoint, stubbed: a sample request and the HTTP clients that answer it."""

from __future__ import annotations

import json
from typing import Any

import httpx2

from tai42_kit.llm.classifier import ChoiceQuestion, ClassifyRequest, NoulQuestion, ScoreQuestion


def sample_classify_request() -> ClassifyRequest:
    """A request asking one question of each kind about a small state."""
    return ClassifyRequest(
        state={"events": ["a", "b"]},
        questions={
            "flag": NoulQuestion(instructions="Is this an alert?"),
            "lane": ChoiceQuestion(instructions="Which lane?", criteria={"events": "an event", "status": "a status"}),
            "severity": ScoreQuestion(instructions="How severe?", criteria=["low", "medium", "high"]),
        },
    )


def _vendor_answer(question: dict) -> dict:
    if question["type"] == "noul":
        return {"type": "noul", "noul": 0.75}
    if question["type"] == "choice":
        labels = list(question["criteria"])
        share = 1.0 / len(labels)
        return {"type": "choice", "choice": labels[0], "probabilities": dict.fromkeys(labels, share), "confidence": 0.9}
    levels = question["criteria"]
    share = 1.0 / len(levels)
    # JSON object keys are strings on the wire; the vendor and the kit both coerce
    # the score legend/probabilities back to integer levels on validation.
    return {
        "type": "score",
        "score": 1.0,
        "legend": {str(index): level for index, level in enumerate(levels)},
        "probabilities": {str(index): share for index in range(len(levels))},
        "confidence": 0.8,
    }


def _vendor_reply(request: httpx2.Request) -> httpx2.Response:
    payload = json.loads(request.content)
    body = {
        "model": payload["model"],
        "answers": {name: _vendor_answer(question) for name, question in payload["questions"].items()},
        "usage": {"input_tokens": 7, "output_tokens": 11},
    }
    return httpx2.Response(200, json=body, headers={"x-typesafe-request-id": "req-vendor"})


def vendor_clients() -> dict[str, Any]:
    """The ``client`` and ``async_client`` a classifier vendor is built with, answering every question it is asked."""
    transport = httpx2.MockTransport(_vendor_reply)
    return {"client": httpx2.Client(transport=transport), "async_client": httpx2.AsyncClient(transport=transport)}
