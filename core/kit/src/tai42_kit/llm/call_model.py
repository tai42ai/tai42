"""A call's model, built whole under one configuration.

A live switch of the configuration rewrites the environment and drops every cached settings in one step. What a build
reads it reads at more than one moment: the provider the deployment selects and the deployment's settings, then the
host's environment, which the provider's library reads in the build's own thread.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable

from tai42_kit.llm.call_settings import DeploymentSettings, selected_provider, settings_for_call_async
from tai42_kit.llm.classifier import ClassifyRequest, ClassifyResponse, get_classifier_async
from tai42_kit.llm.embedding import get_embedding_async
from tai42_kit.llm.models import get_llm_async
from tai42_kit.llm.settings import classifier_settings, embedding_settings, llm_settings
from tai42_kit.settings.cache_registry import settings_generation

__all__ = ["chat_model_for_call", "classifier_model_for_call", "embedding_model_for_call"]

logger = logging.getLogger(__name__)


async def chat_model_for_call(provider: str | None, given: Mapping[str, Any]) -> tuple[str, BaseChatModel]:
    """The chat model of a call that gives ``given``, with its provider: ``provider``, or the deployment's for none."""
    return await _model_for_call(provider, given, llm_settings, get_llm_async)


async def embedding_model_for_call(provider: str | None, given: Mapping[str, Any]) -> tuple[str, Embeddings]:
    """The embedding model of a call that gives ``given``, with its provider, chosen as for a chat model."""
    return await _model_for_call(provider, given, embedding_settings, get_embedding_async)


async def classifier_model_for_call(
    provider: str | None, given: Mapping[str, Any]
) -> tuple[str, Runnable[ClassifyRequest, ClassifyResponse]]:
    """The classifier of a call that gives ``given``, with its provider, chosen as for a chat model."""
    return await _model_for_call(provider, given, classifier_settings, get_classifier_async)


async def _model_for_call[M](
    provider: str | None,
    given: Mapping[str, Any],
    read: Callable[[], DeploymentSettings],
    build: Callable[..., Awaitable[M]],
) -> tuple[str, M]:
    """The model ``build`` makes from ``given`` over the deployment's settings, with the provider it is of.

    The provider, the settings and the environment the build reads are of one configuration: a build that a reload
    fell into, returned or failed, is made again under the configuration the reload left. What a library reads at a
    later request is not covered.
    """
    while True:
        generation = settings_generation()
        deployment = read()
        chosen = provider or selected_provider(deployment)
        try:
            model = await build(chosen, **await settings_for_call_async(chosen, deployment, given))
        except Exception as error:
            if settings_generation() == generation:
                raise
            # The error's text can quote the settings, a key among them.
            logger.info(
                "%s: a settings reload fell into the model's build, which failed (%s); it is built again",
                chosen,
                type(error).__name__,
            )
            continue
        if settings_generation() == generation:
            return chosen, model
