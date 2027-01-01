"""Registry primitives the process-global registries share: staged generations, and the list of an act's providers."""

from tai42_kit.registry.providers import ProviderRegistry
from tai42_kit.registry.staged import NamedFactoryRegistry, StagedGeneration, StagedSlot, same_factory

__all__ = ["NamedFactoryRegistry", "ProviderRegistry", "StagedGeneration", "StagedSlot", "same_factory"]
