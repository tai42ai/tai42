"""The registration of a settings class: what its definition does, and what a taken-out group's return repeats.

A registration extracts and describes the class, enters it in the registry, calls the listeners and
binds the respawn-class fields.
"""

import sys
from collections.abc import Collection
from operator import attrgetter

from pydantic_settings import BaseSettings

from tai42_kit.settings.reader_descriptions import _describe_extracted, _notify
from tai42_kit.settings.registry import _TAKEN_OUT, _enter, _extract
from tai42_kit.settings.respawn_class_env import _bind_registered


def _register(cls: type[BaseSettings]) -> None:
    """Register (or replace) a settings class in the registry by qualified name.

    Every :func:`~tai42_kit.settings.on_settings_registered` listener is then called with the registration, and every
    :func:`~tai42_kit.settings.on_env_reader_described` listener with the group's env-reader
    description, before the respawn-class bind below reads the env, so a listener that edits the
    process env edits what the bind reads. A listener's exception propagates out of the class
    definition.
    While the respawn-class env is bound, each respawn-class field of ``cls`` whose env var is not
    yet bound is bound under the process env as it is now; a var already bound (a re-import's
    re-registration, a second class naming the same var) keeps its first binding.
    """
    info = _extract(cls)
    reader = _describe_extracted(info)
    _enter(info)
    _notify(reader)
    _bind_registered(info)


def register_settings_again(packages: Collection[str]) -> None:
    """Register every group a restore took out whose module lies in one of ``packages`` and is still imported.

    ``packages`` are top-level package names. A module that stays cached defines its classes once, so an
    import of it registers nothing. Each registration is a definition's own: the listeners are called
    and the respawn-class fields bound. A class its module holds no more, or whose module is
    imported no more, is let go of unregistered.
    """
    for name, cls in list(_TAKEN_OUT.items()):
        if cls.__module__.partition(".")[0] not in packages:
            continue
        del _TAKEN_OUT[name]
        module = sys.modules.get(cls.__module__)
        try:
            held = attrgetter(cls.__qualname__)(module)
        except AttributeError:
            continue
        if held is cls:
            _register(cls)
