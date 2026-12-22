"""Tools feature impl behind ``tai42_contract.tools``.

Holds the ``ToolRegistry`` (the requested-tool store keyed by BASE tool name,
each mapped to its structured extension combos, backing the app facade's
``register_tool_info`` / ``unregister_tool_info`` surface), the
``ToolRefsRegistry`` (a base tool's declared composed-tool-names extractor), the
``TemplateRefsRegistry`` (a base tool's declared stored-template-ids extractor), the
``ToolRetryRegistry`` (a base tool's declared retry policy, consumed at the
dispatch seam), the ``ToolTierRegistry`` (a base tool's declared registration
tier, shared by the preset-authoring gate and the run-time fence), the
``ToolExtrasRegistry`` (a base tool's declared door-``extras`` keys, checked by
the visit before a start), and the tool-dispatch adapters that turn a vendor
tool into a callable.
"""

from tai42_skeleton.tools.adapters import (
    lc_tool_to_func,
    mcp_tool_call_wrapper,
    mcp_tool_to_func,
)
from tai42_skeleton.tools.extras import ToolExtrasRegistry
from tai42_skeleton.tools.pause_registry import ToolPauseRegistry
from tai42_skeleton.tools.registry import ToolRegistry
from tai42_skeleton.tools.retry import ToolRetryRegistry
from tai42_skeleton.tools.run_kind_registry import ToolRunKindRegistry
from tai42_skeleton.tools.template_refs import TemplateRefsRegistry
from tai42_skeleton.tools.tier import ToolTierRegistry
from tai42_skeleton.tools.tool_refs import ToolRefsRegistry

__all__ = [
    "TemplateRefsRegistry",
    "ToolExtrasRegistry",
    "ToolPauseRegistry",
    "ToolRefsRegistry",
    "ToolRegistry",
    "ToolRetryRegistry",
    "ToolRunKindRegistry",
    "ToolTierRegistry",
    "lc_tool_to_func",
    "mcp_tool_call_wrapper",
    "mcp_tool_to_func",
]
