"""Proofs of the classifier factory against the real ``langchain_google_genai`` decision model."""

import pytest

from tai42_kit.llm.call_settings import settings_for_call
from tai42_kit.llm.classifier import classifier_build, get_classifier
from tai42_kit.llm.settings import ClassifierSettings

from ._provider_stub import VENDOR_IMPORT_WARNINGS

# The vendor marks its classifier ``@beta``, which warns on construction.
pytestmark = [
    *VENDOR_IMPORT_WARNINGS,
    pytest.mark.filterwarnings("ignore::langchain_core._api.beta_decorator.LangChainBetaWarning"),
]


def test_every_classifier_setting_reaches_the_vendor_class(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LLM_PROVIDER_CLASSIFIER", "google")
    monkeypatch.setenv("CLASSIFIER_MODEL", "m")
    monkeypatch.setenv("CLASSIFIER_API_KEY", "k")
    monkeypatch.setenv("CLASSIFIER_BASE_URL", "http://provider.invalid")
    monkeypatch.setenv("CLASSIFIER_TIMEOUT", "9")
    settings = settings_for_call("google", ClassifierSettings(), {})
    assert set(settings) == {"model", "api_key", "base_url", "timeout"}

    built = classifier_build("google").import_class()(**settings)
    assert (built.model, built.base_url, built.timeout) == ("m", "http://provider.invalid", 9)
    assert built.google_api_key.get_secret_value() == "k"
    assert get_classifier("google", **settings) is get_classifier("google", **settings)


def test_connection_names():
    connection = classifier_build("google").connection()
    assert connection.channel == {"base_url", "client"}
    assert connection.key == {"api_key", "google_api_key"}
