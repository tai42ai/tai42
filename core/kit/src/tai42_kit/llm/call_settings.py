"""The settings a call's model is built from: the deployment's, with the call's own over them.

The deployment's address and key belong to the provider the deployment selects: a call naming another provider
takes neither, and that provider's client looks its own key up. A call that sets its own channel — an address, a
proxy, or a transport or HTTP client of its own — is sent to a server the caller chose, so no key of the deployment
goes with it: not the deployment's configured key, and not the provider's key variable in the host's environment,
which the provider's client reads when it is handed no key. Such a call carries its own key, or :data:`NO_KEY` in
its place, and none of the deployment's extra model parameters. Its settings hold :data:`OWN_CHANNEL`, under which
the build keeps off it the custom headers, the organization and the project the host's environment sets for the
provider's client.
"""

import asyncio
from collections.abc import Mapping
from typing import Any

from tai42_kit.llm._carry import NO_KEY, OWN_CHANNEL, is_blank
from tai42_kit.llm._provider_build import ProviderBuild
from tai42_kit.llm.classifier import classifier_build
from tai42_kit.llm.embedding import embedding_build
from tai42_kit.llm.models import chat_build
from tai42_kit.llm.settings import ClassifierSettings, EmbeddingSettings, LLMSettings, llm_provider_settings

__all__ = [
    "NO_KEY",
    "OWN_CHANNEL",
    "DeploymentSettings",
    "selected_provider",
    "settings_for_call",
    "settings_for_call_async",
]

type DeploymentSettings = LLMSettings | EmbeddingSettings | ClassifierSettings

# The names the deployment's settings hold their address and their key under.
_ADDRESS_AND_KEY = ("base_url", "api_key")


def settings_for_call(provider: str, deployment: DeploymentSettings, given: Mapping[str, Any]) -> dict[str, Any]:
    """``given`` merged over ``deployment``'s settings, for a model of ``provider``.

    The deployment's address and key are taken only where the deployment selects ``provider``. A channel setting
    or a key given null or empty is not given. Where ``given`` sets a channel setting of the provider's build, the
    deployment's address, key and ``model_kwargs`` are left out, the provider's check runs over ``given``, and
    a call that names no key (in any form the build takes one) gets :data:`NO_KEY`, and :data:`OWN_CHANNEL` is set.
    A deployment setting gives way to the call's own, under whichever name of the same field the call gives it. A
    ``provider`` or an :data:`OWN_CHANNEL` among ``given`` raises ``ValueError``.
    """
    return _merged(provider, selected_provider(deployment), deployment, given)


async def settings_for_call_async(
    provider: str, deployment: DeploymentSettings, given: Mapping[str, Any]
) -> dict[str, Any]:
    """:func:`settings_for_call` with its merge in a worker thread: the provider's library would hold the event loop.

    The provider the deployment selects is read here, on the loop, in the step that handed over the deployment's
    settings: a live switch of the provider cannot fall between the two reads, so the key of the provider the
    deployment selected goes to no other provider.
    """
    selected = selected_provider(deployment)
    return await asyncio.to_thread(_merged, provider, selected, deployment, given)


def _merged(provider: str, selected: str, deployment: DeploymentSettings, given: Mapping[str, Any]) -> dict[str, Any]:
    """:func:`settings_for_call` for a deployment that selects ``selected``, read with its settings."""
    configured = deployment.with_fallbacks({})
    if provider != selected:
        configured = _without(configured, _ADDRESS_AND_KEY)
    if not given:
        return configured
    if "provider" in given:
        raise ValueError(f"{provider}: provider: is not a setting of the model; it is named beside the settings")
    if OWN_CHANNEL in given:
        raise ValueError(f"{provider}: {OWN_CHANNEL}: is not a setting of the model")
    build = _build(provider, deployment)
    connection = build.connection()
    reached = connection.channel | connection.key
    given = {name: value for name, value in given.items() if name not in reached or not is_blank(value)}
    own_channel = not connection.channel.isdisjoint(given)
    if own_channel:
        with build.refusals_named(provider, given):
            connection.check(given)
        configured = _without(configured, (*_ADDRESS_AND_KEY, "model_kwargs"))
    merged = {**_beside(build, configured, given), **given}
    if own_channel:
        with build.refusals_named(provider, given):
            keyless = connection.key.isdisjoint(given) and not connection.key_elsewhere(given)
        if keyless:
            merged["api_key"] = NO_KEY
        merged[OWN_CHANNEL] = True
    return merged


def _without(settings: Mapping[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {name: value for name, value in settings.items() if name not in names}


def _beside(build: ProviderBuild[Any], configured: Mapping[str, Any], given: Mapping[str, Any]) -> dict[str, Any]:
    """The settings of ``configured`` the call does not give itself, flat or inside its ``model_kwargs``."""
    nested = given.get("model_kwargs")
    taken = tuple(
        name
        # A ``model_kwargs`` that is no object names no setting; the build refuses it.
        for own in {*given, *(nested if isinstance(nested, Mapping) else ())}
        for name in build.setting_names(own)
    )
    left = _without(configured, taken)
    if "model_kwargs" in left:
        left["model_kwargs"] = _without(left["model_kwargs"], taken)
    return left


def selected_provider(deployment: DeploymentSettings) -> str:
    """The provider the deployment selects for ``deployment``'s kind of model."""
    match deployment:
        case LLMSettings():
            return llm_provider_settings().llm
        case EmbeddingSettings():
            return llm_provider_settings().embedding
        case ClassifierSettings():
            return llm_provider_settings().classifier


def _build(provider: str, deployment: DeploymentSettings) -> ProviderBuild[Any]:
    match deployment:
        case LLMSettings():
            return chat_build(provider)
        case EmbeddingSettings():
            return embedding_build(provider)
        case ClassifierSettings():
            return classifier_build(provider)
