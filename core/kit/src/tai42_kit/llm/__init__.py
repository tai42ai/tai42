"""LLM provider factories + the LangGraph checkpoint registry.

The chat-model, embedding, and classifier factories cache per ``(provider,
kwargs)`` and import their langchain provider package lazily inside the build;
the registry accessor returns the running event loop's singleton that pools
checkpoint connection resources. Importing this package pulls
``langchain_core`` / ``langgraph`` — that is the opt-in boundary (``import
tai42_kit`` pulls no LangChain).
"""

from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry
from tai42_kit.llm.classifier import get_classifier, get_classifier_async
from tai42_kit.llm.embedding import get_embedding, get_embedding_async
from tai42_kit.llm.models import (
    ToolNameTooLongError,
    check_tool_name,
    get_llm,
    get_llm_async,
    system_prompt_cache_mark,
)
from tai42_kit.llm.monitoring_callbacks import MonitoringCallbackHandler, declared_chain_payload
from tai42_kit.llm.replay import ModelCallNotRecordedError, ModelReplayFormatError
from tai42_kit.llm.run_trace import bind_run_trace

__all__ = [
    "ModelCallNotRecordedError",
    "ModelReplayFormatError",
    "MonitoringCallbackHandler",
    "ToolNameTooLongError",
    "bind_run_trace",
    "check_tool_name",
    "checkpoint_registry",
    "declared_chain_payload",
    "get_classifier",
    "get_classifier_async",
    "get_embedding",
    "get_embedding_async",
    "get_llm",
    "get_llm_async",
    "system_prompt_cache_mark",
]
