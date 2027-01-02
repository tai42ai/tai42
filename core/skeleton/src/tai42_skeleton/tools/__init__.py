"""Tools feature impl behind ``tai42_contract.tools``.

Holds the ``ToolRegistry`` (the requested-tool store keyed by BASE tool name,
each mapped to its structured extension combos, backing the app facade's
``register_tool_info`` / ``unregister_tool_info`` surface), the
``ToolRefsRegistry`` (a base tool's declared composed-tool-names extractor), the
``TemplateRefsRegistry`` (a base tool's declared stored-template-ids extractor), the
``ToolTierRegistry`` (a base tool's declared registration tier, shared by the
preset-authoring gate and the run-time fence), the
``ToolExtrasRegistry`` (a base tool's declared door-``extras`` keys, checked by
the visit before a start), and the tool-dispatch adapters that turn a vendor
tool into a callable.
"""
