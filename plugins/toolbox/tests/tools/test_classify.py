"""Tests for the ``classify`` tool: provider selection, settings fallbacks, the
typed request/response round trip against a fake classifier, the discriminated
question schema, registration, and the missing-extra install hint."""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Callable
from typing import Any

import pytest
from fastmcp.utilities.types import get_cached_typeadapter
from pydantic import JsonValue, SecretStr, ValidationError
from tai42_kit.llm.call_settings import NO_KEY
from tai42_kit.llm.classifier import ClassifyQuestion, ClassifyResponse, NoulAnswer, NoulQuestion
from tai42_kit.llm.settings import ClassifierSettings, LLMProviderSettings

from tai42_toolbox.tools.classify import classify

_STATE: JsonValue = {"event": "status_changed", "level": "info"}
_QUESTIONS: dict[str, ClassifyQuestion] = {"is_alert": NoulQuestion(instructions="Is this an alert?")}
_RESPONSE = ClassifyResponse(model="jev-latest", answers={"is_alert": NoulAnswer(type="noul", noul=0.75)})


class _FakeClassifier:
    """A fake classifier runnable that records the request it is invoked with and
    returns a fixed :class:`ClassifyResponse`."""

    def __init__(self) -> None:
        self.received: Any = None

    async def ainvoke(self, request: Any) -> ClassifyResponse:
        self.received = request
        return _RESPONSE


def _serve_classifier(monkeypatch: pytest.MonkeyPatch, classifier: _FakeClassifier | None = None) -> dict[str, Any]:
    """Make the tool's classifier factory serve ``classifier`` (a fresh fake per call when omitted); the
    returned map records the factory's ``provider`` and ``kwargs``."""
    captured: dict[str, Any] = {}

    async def fake_get_classifier_async(provider: str, **kwargs: Any) -> _FakeClassifier:
        captured["provider"] = provider
        captured["kwargs"] = kwargs
        return classifier if classifier is not None else _FakeClassifier()

    monkeypatch.setattr("tai42_kit.llm.call_model.get_classifier_async", fake_get_classifier_async)
    return captured


def test_classify_uses_the_configured_provider_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _serve_classifier(monkeypatch)

    asyncio.run(classify(_STATE, _QUESTIONS))
    # The default provider comes from llm_provider_settings().classifier.
    assert captured["provider"] == "typesafe"


def test_classify_honours_an_explicit_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _serve_classifier(monkeypatch)
    monkeypatch.setattr(
        "tai42_kit.llm.call_settings.llm_provider_settings", lambda: LLMProviderSettings(classifier="configured")
    )

    asyncio.run(classify(_STATE, _QUESTIONS, classifier_provider="typesafe"))
    assert captured["provider"] == "typesafe"


def test_classifier_settings_flow_into_the_factory_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _serve_classifier(monkeypatch)

    # A CLASSIFIER_* env value binds onto the configured settings and must reach
    # the provider factory as a kwarg. Read settings fresh so the env is honoured
    # rather than a process-cached instance.
    monkeypatch.setenv("CLASSIFIER_BASE_URL", "http://classifier.example")
    monkeypatch.setattr("tai42_kit.llm.call_model.classifier_settings", lambda: ClassifierSettings())
    asyncio.run(classify(_STATE, _QUESTIONS))
    assert captured["kwargs"]["base_url"] == "http://classifier.example"
    # The configured model default also flows through.
    assert captured["kwargs"]["model"] == "jev-latest"


def test_classifier_kwargs_win_over_the_configured_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _serve_classifier(monkeypatch)

    monkeypatch.setenv("CLASSIFIER_MODEL", "from-settings")
    monkeypatch.setattr("tai42_kit.llm.call_model.classifier_settings", lambda: ClassifierSettings())
    asyncio.run(classify(_STATE, _QUESTIONS, classifier_kwargs={"model": "from-caller"}))
    assert captured["kwargs"]["model"] == "from-caller"


def test_an_address_and_no_key_carry_no_key_of_the_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _serve_classifier(monkeypatch)

    monkeypatch.setattr(
        "tai42_kit.llm.call_model.classifier_settings",
        lambda: ClassifierSettings(api_key=SecretStr("deployment-key")),
    )
    asyncio.run(classify(_STATE, _QUESTIONS, classifier_kwargs={"base_url": "http://127.0.0.1:1"}))
    assert captured["kwargs"]["base_url"] == "http://127.0.0.1:1"
    assert captured["kwargs"]["api_key"] == NO_KEY


def test_an_http_client_and_no_key_carry_no_address_or_key_of_the_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _serve_classifier(monkeypatch)
    client = object()

    monkeypatch.setattr(
        "tai42_kit.llm.call_model.classifier_settings",
        lambda: ClassifierSettings(api_key=SecretStr("deployment-key"), base_url="http://deployment.invalid"),
    )
    asyncio.run(classify(_STATE, _QUESTIONS, classifier_kwargs={"client": client}))
    assert captured["kwargs"]["client"] is client
    assert "base_url" not in captured["kwargs"]
    assert captured["kwargs"]["api_key"] == NO_KEY


def test_classify_returns_the_typed_response_from_the_runnable(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeClassifier()
    _serve_classifier(monkeypatch, fake)

    result = asyncio.run(classify(_STATE, _QUESTIONS))
    # The tool returns exactly the ClassifyResponse the runnable produced.
    assert result is _RESPONSE
    # The runnable was invoked with a ClassifyRequest carrying the passed state and questions.
    assert fake.received.state == _STATE
    assert fake.received.questions == _QUESTIONS


def test_empty_questions_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve_classifier(monkeypatch)

    # ClassifyRequest.questions is min_length=1, so an empty mapping is a loud
    # validation error rather than an empty classification.
    with pytest.raises(ValidationError):
        asyncio.run(classify(_STATE, {}))


def test_questions_schema_carries_the_discriminated_union() -> None:
    # The tool adapter derives the presented input schema via a pydantic TypeAdapter
    # over the function signature, so ``questions`` carries the three-variant union
    # discriminated on ``type``.
    schema = get_cached_typeadapter(classify).json_schema()
    question_schema = schema["properties"]["questions"]["additionalProperties"]
    assert question_schema["discriminator"]["propertyName"] == "type"
    assert len(question_schema["oneOf"]) == 3


def test_registration(load_registrations: Callable[[str], Any], null_app: Any) -> None:
    app = load_registrations("tai42_toolbox.tools.classify")
    assert set(app.tools.registered) == {"classify"}
    # The tool is tagged for the classifier group.
    assert null_app.tools.tags["classify"] == {"classifier"}


def test_missing_model_layer_raises_install_hint(force_missing_import: Callable[[str, list[str]], None]) -> None:
    force_missing_import("langchain_core", ["tai42_toolbox.tools.classify", "tai42_kit.llm.classifier"])
    with pytest.raises(ImportError, match=r"tai42-toolbox\[classifier\]"):
        importlib.import_module("tai42_toolbox.tools.classify")


def test_without_the_providers_package_the_tool_loads_and_a_call_raises_the_install_hint(
    force_missing_import: Callable[[str, list[str]], None],
) -> None:
    force_missing_import("langchain_typesafe", ["tai42_toolbox.tools.classify", "tai42_kit.llm.classifier"])
    loaded = importlib.import_module("tai42_toolbox.tools.classify")
    with pytest.raises(ImportError, match=r"tai42-toolbox\[classifier\]"):
        asyncio.run(loaded.classify(_STATE, _QUESTIONS))
