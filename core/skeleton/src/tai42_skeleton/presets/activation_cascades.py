"""The process-wide preset activation-cascade registry — the body behind ``app.presets.register_activation_cascade``.

A base-tool plugin that keeps records beside its presets registers a cascade under its base-tool name
when its module loads. The doors that change a preset's active version call the cascades of its base
tool, in registration order.

The registry is reset on every ``start()`` so a reload re-imports the tool modules and re-registers
cleanly. Registering the same cascade twice under one base tool raises loudly.
"""

from __future__ import annotations

from tai42_contract.presets import PresetActivationCascade


class PresetActivationCascadeRegistry:
    """The process-wide map from a base-tool name to its registered activation cascades."""

    def __init__(self) -> None:
        """Start with no cascades registered."""
        self._cascades: dict[str, list[PresetActivationCascade]] = {}

    def register(self, base_tool: str, cascade: PresetActivationCascade) -> None:
        """Register ``cascade`` under ``base_tool``, raising on a double registration."""
        cascades = self._cascades.setdefault(base_tool, [])
        if cascade in cascades:
            raise ValueError(f"this activation cascade is already registered for base tool {base_tool!r}")
        cascades.append(cascade)

    def for_base_tool(self, base_tool: str) -> list[PresetActivationCascade]:
        """The cascades registered for ``base_tool``, in registration order; empty when none is."""
        return list(self._cascades.get(base_tool, ()))

    def reset(self) -> None:
        """Clear every registered cascade (called on each ``start()``)."""
        self._cascades.clear()
