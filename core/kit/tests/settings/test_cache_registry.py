"""settings_cache registry: cached accessors register for the global reset,
caches clear before custom hooks run, and hooks see fresh values. The epoch
stamp + sweep find a retired-epoch instance a holder kept alive, and skip
primitives, and never roster an instance whose settings change only by a process
respawn or restart."""

import gc
import logging
from typing import ClassVar, cast

import pytest
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tai42_kit.client_epoch import advance_client_epoch, current_client_epoch
from tai42_kit.settings import ReloadClass, TaiBaseSettings, cache_registry
from tai42_kit.settings.cache_registry import (
    _EPOCH_STAMP_ATTR,
    keyed_settings_cache,
    register_settings_reset,
    reset_all_settings,
    restamp_settings_born_after,
    settings_birth_mark,
    settings_cache,
    sweep_stale_settings,
)
from tai42_kit.settings.testing import registrations_kept
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking


@pytest.fixture(autouse=True)
def _isolated_registry():
    """Snapshot the global registry, the stamp roster and the settings registry so test state doesn't leak.

    Restored in this fixture's own teardown, before the suite's settings reset runs,
    so a hook a test registers never reaches that reset, and a settings group a test
    defines never stays registered.
    """
    saved = (cache_registry._CACHE_CLEARS, cache_registry._RESET_HOOKS, cache_registry._stamp_roster)
    cache_registry._CACHE_CLEARS = dict(saved[0])
    cache_registry._RESET_HOOKS = dict(saved[1])
    cache_registry._stamp_roster = list(saved[2])
    with registrations_kept():
        yield
    cache_registry._CACHE_CLEARS, cache_registry._RESET_HOOKS, cache_registry._stamp_roster = saved


def test_settings_cache_caches_and_resets():
    calls = []

    @settings_cache
    def accessor() -> int:
        calls.append(1)
        return len(calls)

    assert accessor() == 1
    assert accessor() == 1
    reset_all_settings()
    assert accessor() == 2


def test_a_value_read_before_a_reset_is_not_kept_after_it():
    source = {"value": "old"}
    in_read = [reset_all_settings]

    @settings_cache
    def accessor() -> str:
        value = source["value"]
        while in_read:
            # The configuration changes and is reset between this read and its return.
            source["value"] = "new"
            in_read.pop()()
        return value

    assert accessor() == "old"
    assert accessor() == "new"


def test_a_value_read_before_the_accessor_was_defined_again_is_not_kept_after_it():
    def define(value: str, in_read: list):
        @settings_cache
        def redefined() -> str:
            while in_read:
                in_read.pop()()
            return value

        return redefined

    accessor = define("old", [lambda: define("new", [])])

    assert accessor() == "old"
    assert accessor() == "new"


def test_a_falsy_value_is_cached():
    calls = []

    @settings_cache
    def accessor() -> None:
        calls.append(1)

    assert accessor() is None
    assert accessor() is None
    assert calls == [1]


def test_reset_clears_caches_before_hooks():
    order = []

    @settings_cache
    def accessor() -> str:
        order.append("accessor-built")
        return "value"

    accessor()
    order.clear()

    @register_settings_reset
    def hook() -> None:
        order.append("hook")
        accessor()

    reset_all_settings()
    assert order == ["hook", "accessor-built"]


def test_reregistration_is_idempotent():
    # A module re-import re-runs the decorator with a new function object of
    # the same qualified name — it must replace, not accumulate.
    calls = []

    def make():
        @register_settings_reset
        def hook() -> None:
            calls.append(1)

        return hook

    make()
    make()
    reset_all_settings()
    assert sum(calls) == 1


def test_hook_failure_propagates():
    @register_settings_reset
    def broken() -> None:
        raise RuntimeError("bad settings")

    with pytest.raises(RuntimeError, match="bad settings"):
        reset_all_settings()


def _of_type(findings, cls):
    suffix = f".{cls.__qualname__}"
    return [h for h in findings if h.settings_type.endswith(suffix)]


def test_sweep_finds_stale_instance_held_by_a_holder():
    class _HeldSettings(BaseSettings):
        value: int = 1

    holder = {}

    @settings_cache
    def accessor() -> _HeldSettings:
        return _HeldSettings()

    holder["s"] = accessor()  # constructed + stamped at epoch 0, kept alive
    retired = advance_client_epoch()

    found = _of_type(sweep_stale_settings(retired), _HeldSettings)
    assert len(found) == 1
    assert found[0].epoch == retired
    assert found[0].holders  # gc.get_referrers named at least one holder


def test_sweep_ignores_released_instance():
    class _FreedSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _FreedSettings:
        return _FreedSettings()

    accessor()  # constructed + stamped, held only by the lru_cache
    retired = advance_client_epoch()
    reset_all_settings()  # clears the cache -> the instance is released
    gc.collect()

    assert _of_type(sweep_stale_settings(retired), _FreedSettings) == []


def test_stamp_is_invisible_to_model_dump():
    class _DumpedSettings(BaseSettings):
        value: int = 7

    @settings_cache
    def accessor() -> _DumpedSettings:
        return _DumpedSettings()

    inst = accessor()
    assert _EPOCH_STAMP_ATTR not in inst.model_dump()  # stamp excluded from dumps
    assert getattr(inst, _EPOCH_STAMP_ATTR) == 0  # but present, at the birth epoch


def test_primitive_returns_are_not_stamped():
    @settings_cache
    def config_mode() -> str:
        return "prod"

    before = len(cache_registry._stamp_roster)
    assert config_mode() == "prod"  # a non-model accessor works and is exempt
    assert len(cache_registry._stamp_roster) == before  # nothing rostered


def test_sweep_is_epoch_selective():
    class _OldSettings(BaseSettings):
        value: int = 1

    class _NewSettings(BaseSettings):
        value: int = 1

    old = _OldSettings()
    cache_registry._stamp_settings(old)  # stamped at epoch 0
    advance_client_epoch()  # current epoch 1
    new = _NewSettings()
    cache_registry._stamp_settings(new)  # stamped at epoch 1
    advance_client_epoch()  # current epoch 2, so epoch 1 is now genuinely retired

    found = sweep_stale_settings(1)
    # Only the epoch-1 instance matches retired_epoch=1; the epoch-0 one is skipped.
    assert _of_type(found, _NewSettings)
    assert not _of_type(found, _OldSettings)
    assert old.value == 1  # keep both instances alive to the sweep above
    assert new.value == 1


def test_sweep_tolerates_dead_roster_refs():
    import weakref

    class _Ghost(BaseSettings):
        value: int = 1

    ghost = _Ghost()
    dead = cast("weakref.ref[BaseSettings]", weakref.ref(ghost))
    del ghost
    gc.collect()
    assert dead() is None  # referent gone; the ref lingers in the roster
    cache_registry._stamp_roster.append(dead)
    # The sweep skips the dead ref instead of dereferencing None.
    sweep_stale_settings(advance_client_epoch())


def test_sweep_rejects_current_epoch():
    # The current epoch is never "retired": sweeping it would flag every live
    # current instance as a leak, so it is rejected loudly.
    with pytest.raises(ValueError, match="retired epoch"):
        sweep_stale_settings(current_client_epoch())


def test_sweep_rejects_future_epoch():
    with pytest.raises(ValueError, match="retired epoch"):
        sweep_stale_settings(current_client_epoch() + 5)


def test_concurrent_stamp_and_sweep_do_not_corrupt_roster():
    import threading

    class _Conc(BaseSettings):
        value: int = 1

    def _live_count() -> int:
        return sum(1 for ref in cache_registry._stamp_roster if ref() is not None)

    baseline = _live_count()
    held: list[_Conc] = []  # keep every stamped instance alive so no ref is pruned
    per_thread = 50
    n_threads = 8
    barrier = threading.Barrier(n_threads + 1)

    def stamp() -> None:
        barrier.wait(WAIT_TIMEOUT_S)
        for _ in range(per_thread):
            inst = _Conc()
            held.append(inst)
            cache_registry._stamp_settings(inst)

    threads = [threading.Thread(target=stamp) for _ in range(n_threads)]
    for t in threads:
        t.start()
    barrier.wait(WAIT_TIMEOUT_S)
    # Sweep concurrently against the ongoing appends; -1 is a retired epoch that
    # matches no stamp, so this only exercises the lock-guarded roster snapshot.
    for _ in range(per_thread):
        assert sweep_stale_settings(-1) == []
    poll_until_blocking(lambda: not any(t.is_alive() for t in threads))

    # Every stamped, still-held instance is rostered exactly once (no lost or
    # duplicated append under concurrency).
    assert _live_count() == baseline + n_threads * per_thread


def test_unhashable_settings_are_rostered_by_weakref():
    class _UnhashableSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _UnhashableSettings:
        return _UnhashableSettings()

    inst = accessor()
    with pytest.raises(TypeError):
        hash(inst)  # the unhashable shape the roster (a list of weakrefs) tolerates
    retired = advance_client_epoch()
    assert _of_type(sweep_stale_settings(retired), _UnhashableSettings)


def test_sweep_does_not_report_an_instance_only_cyclic_garbage_keeps():
    class _CycledSettings(BaseSettings):
        value: int = 1

    gc.collect()
    gc.disable()  # keep the cycle uncollected until the sweep looks
    try:
        cycle: list[object] = [_CycledSettings()]
        cycle.append(cycle)
        cache_registry._stamp_settings(cycle[0])
        retired = advance_client_epoch()
        del cycle  # now unreachable: only the cycle itself keeps the instance
        found = _of_type(sweep_stale_settings(retired), _CycledSettings)
    finally:
        gc.enable()

    assert found == []


def _hold_while_sweeping(accessor) -> list:
    held = accessor()
    retired = advance_client_epoch()
    found = sweep_stale_settings(retired)
    assert held.value == 1
    return found


def test_sweep_names_an_executing_frame_holding_the_instance(caplog):
    class _FrameHeldSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _FrameHeldSettings:
        return _FrameHeldSettings()

    found = _of_type(_hold_while_sweeping(accessor), _FrameHeldSettings)
    reset_all_settings()

    assert len(found) == 1
    frame_holders = [h for h in found[0].holders if h.startswith("frame ")]
    assert len(frame_holders) == 1
    assert frame_holders[0].startswith("frame _hold_while_sweeping (")
    assert frame_holders[0].endswith(f"{__file__}:{_hold_while_sweeping.__code__.co_firstlineno + 3})")
    assert "<unknown>" not in caplog.text
    assert "frame _hold_while_sweeping (" in caplog.text


async def _hold_across_await(accessor, gate) -> None:
    held = accessor()
    await gate
    assert held.value == 1


async def test_sweep_names_a_suspended_coroutine_holding_the_instance():
    import asyncio

    class _CoroHeldSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _CoroHeldSettings:
        return _CoroHeldSettings()

    gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(_hold_across_await(accessor, gate))
    await asyncio.sleep(0)  # the task now waits on the gate, holding its settings
    retired = advance_client_epoch()
    reset_all_settings()
    found = _of_type(sweep_stale_settings(retired), _CoroHeldSettings)
    gate.set_result(None)
    await task

    assert len(found) == 1
    line = _hold_across_await.__code__.co_firstlineno + 2
    assert f"coroutine _hold_across_await ({__file__}:{line})" in found[0].holders


def _hold_across_yield(accessor):
    held = accessor()
    yield
    assert held.value == 1


def test_sweep_names_a_suspended_generator_holding_the_instance():
    class _GenHeldSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _GenHeldSettings:
        return _GenHeldSettings()

    suspended = _hold_across_yield(accessor)
    next(suspended)  # the generator now waits at its yield, holding its settings
    retired = advance_client_epoch()
    reset_all_settings()
    found = _of_type(sweep_stale_settings(retired), _GenHeldSettings)
    with pytest.raises(StopIteration):
        next(suspended)

    assert len(found) == 1
    line = _hold_across_yield.__code__.co_firstlineno + 2
    assert f"generator _hold_across_yield ({__file__}:{line})" in found[0].holders


async def _hold_across_async_yield(accessor):
    held = accessor()
    yield
    assert held.value == 1


async def test_sweep_names_a_suspended_async_generator_holding_the_instance():
    class _AsyncGenHeldSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _AsyncGenHeldSettings:
        return _AsyncGenHeldSettings()

    suspended = _hold_across_async_yield(accessor)
    await anext(suspended)  # the async generator now waits at its yield, holding its settings
    retired = advance_client_epoch()
    reset_all_settings()
    found = _of_type(sweep_stale_settings(retired), _AsyncGenHeldSettings)
    with pytest.raises(StopAsyncIteration):
        await anext(suspended)

    assert len(found) == 1
    line = _hold_across_async_yield.__code__.co_firstlineno + 2
    assert f"async generator _hold_across_async_yield ({__file__}:{line})" in found[0].holders


_KEPT_ERRORS: list[BaseException] = []
_KEPT_SETTINGS: list[BaseSettings] = []


def _raise_holding(accessor) -> None:
    held = accessor()
    raise RuntimeError(f"failed with {held.value}")


def test_sweep_names_a_finished_frame_a_kept_traceback_holds():
    class _TracebackHeldSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _TracebackHeldSettings:
        return _TracebackHeldSettings()

    try:
        _raise_holding(accessor)
    except RuntimeError as exc:
        _KEPT_ERRORS.append(exc)  # a live traceback keeps the finished frame and its locals
    try:
        retired = advance_client_epoch()
        reset_all_settings()
        found = _of_type(sweep_stale_settings(retired), _TracebackHeldSettings)
    finally:
        _KEPT_ERRORS.clear()

    assert len(found) == 1
    line = _raise_holding.__code__.co_firstlineno + 2
    assert f"frame _raise_holding ({__file__}:{line})" in found[0].holders


def test_sweep_still_reports_a_module_level_reference_after_collecting():
    class _ModuleHeldSettings(BaseSettings):
        value: int = 1

    @settings_cache
    def accessor() -> _ModuleHeldSettings:
        return _ModuleHeldSettings()

    _KEPT_SETTINGS.append(accessor())
    try:
        retired = advance_client_epoch()
        reset_all_settings()
        found = _of_type(sweep_stale_settings(retired), _ModuleHeldSettings)
    finally:
        _KEPT_SETTINGS.clear()

    assert len(found) == 1
    assert found[0].holders == ("builtins.list",)


def test_restamp_moves_only_the_instances_born_after_the_mark_into_the_current_epoch():
    class _EarlierSettings(BaseSettings):
        value: int = 1

    class _LaterSettings(BaseSettings):
        value: int = 1

    earlier = _EarlierSettings()
    cache_registry._stamp_settings(earlier)
    mark = settings_birth_mark()
    later = _LaterSettings()
    cache_registry._stamp_settings(later)
    retired = advance_client_epoch()

    restamp_settings_born_after(mark)

    found = sweep_stale_settings(retired)
    # The instance read before the mark still belongs to the retired epoch and is reported;
    # the one read after it now carries the current epoch and is not.
    assert _of_type(found, _EarlierSettings)
    assert not _of_type(found, _LaterSettings)
    assert getattr(later, _EPOCH_STAMP_ATTR) == current_client_epoch()
    assert earlier.value == later.value == 1


def test_a_restamped_instance_is_reported_when_its_own_epoch_retires():
    class _GenerationSettings(BaseSettings):
        value: int = 1

    mark = settings_birth_mark()
    kept = _GenerationSettings()
    cache_registry._stamp_settings(kept)
    advance_client_epoch()
    restamp_settings_born_after(mark)
    own_epoch = advance_client_epoch()

    found = _of_type(sweep_stale_settings(own_epoch), _GenerationSettings)
    assert len(found) == 1
    assert found[0].epoch == own_epoch
    assert kept.value == 1


def test_the_birth_mark_advances_with_each_stamped_instance():
    class _MarkedSettings(BaseSettings):
        value: int = 1

    before = settings_birth_mark()
    first = _MarkedSettings()
    cache_registry._stamp_settings(first)
    after = settings_birth_mark()
    assert after > before
    assert settings_birth_mark() == after  # reading the mark constructs nothing


class _AccessorSettings(BaseSettings):
    value: int = 1


def _register_accessor(value: int = 1):
    """Register a zero-arg accessor under one fixed qualified name, as each import of its module does."""

    @settings_cache
    def accessor_settings() -> _AccessorSettings:
        return _AccessorSettings(value=value)

    return accessor_settings


def test_a_re_registered_accessor_is_the_one_accessor_rebound_to_the_new_function():
    first = _register_accessor(value=1)
    first_instance = first()
    again = _register_accessor(value=2)  # the re-import defines the accessor again under the same name

    assert again is first
    # The re-bind dropped the cache: the next read constructs through the new function.
    assert first() is not first_instance
    assert first().value == 2


def test_every_holder_of_a_re_registered_accessor_reads_the_current_configuration_after_a_reset(monkeypatch):
    class _EnvSettings(BaseSettings):
        level: int = 0

    def _register():
        @settings_cache
        def env_accessor_settings() -> _EnvSettings:
            return _EnvSettings()

        return env_accessor_settings

    monkeypatch.setenv("LEVEL", "1")
    boot_name = _register()  # what an object built at boot keeps resolving
    assert boot_name().level == 1
    reloaded_name = _register()  # the reload re-imports the module
    monkeypatch.setenv("LEVEL", "2")
    reset_all_settings()

    assert boot_name().level == 2
    assert boot_name() is reloaded_name()


def test_an_instance_read_through_an_earlier_name_during_a_build_belongs_to_the_new_generation():
    earlier = _register_accessor()
    earlier()
    reset_all_settings()
    mark = settings_birth_mark()
    current = _register_accessor()  # the build re-imports the module
    instance = earlier()  # code of the replaced generation reads through the name it holds
    retired = advance_client_epoch()

    restamp_settings_born_after(mark)

    # One accessor per name: the instance is the one shared instance of the new generation.
    assert instance is current()
    assert getattr(instance, _EPOCH_STAMP_ATTR) == current_client_epoch()
    del instance
    assert _of_type(sweep_stale_settings(retired), _AccessorSettings) == []


def test_a_name_re_registered_with_the_other_call_shape_is_refused():
    def zero_arg() -> _AccessorSettings:
        return _AccessorSettings()

    def one_arg(key: str) -> _AccessorSettings:
        return _AccessorSettings()

    # Both definitions carry one qualified name, as a module re-import that changed the
    # accessor's call shape would.
    zero_arg.__qualname__ = one_arg.__qualname__ = "shape_settings"
    settings_cache(zero_arg)
    with pytest.raises(TypeError, match="zero-argument accessor; it cannot become a one-argument one"):
        keyed_settings_cache(one_arg)


def _hold_through_a_reload[S: BaseSettings](settings_cls: type[S]) -> tuple[S, int]:
    """Build ``settings_cls`` through a cached accessor, keep it, and retire its epoch."""

    @settings_cache
    def accessor() -> S:
        return settings_cls()

    held = accessor()
    return held, advance_client_epoch()


_SWEEP_LOGGER = "tai42_kit.settings.cache_registry"


def _sweep_reports(caplog: pytest.LogCaptureFixture, settings_cls: type) -> list[logging.LogRecord]:
    """The sweep's stale-instance reports about ``settings_cls``.

    The sweep reports every group held across the retired epoch, so a group some
    other imported module holds is reported too; a test reads only its own group's.
    """
    report = f"Stale settings instance {settings_cls.__module__}.{settings_cls.__qualname__} (epoch "
    return [r for r in caplog.records if r.name == _SWEEP_LOGGER and r.getMessage().startswith(report)]


@pytest.mark.parametrize("disposition", ["recycle", "excluded"])
def test_a_held_group_that_changes_only_by_respawn_is_never_reported(caplog, disposition):
    class _RespawnOnlySettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RESPAWNONLY_")
        reload_class: ClassVar[ReloadClass] = cast(ReloadClass, disposition)

        value: int = 1

    caplog.set_level(logging.ERROR, logger=_SWEEP_LOGGER)
    held, retired = _hold_through_a_reload(_RespawnOnlySettings)

    assert _of_type(sweep_stale_settings(retired), _RespawnOnlySettings) == []
    assert _sweep_reports(caplog, _RespawnOnlySettings) == []
    assert held.value == 1


def test_a_group_that_changes_only_by_respawn_is_not_rostered():
    class _UnrosteredSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="UNROSTERED_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        value: int = 1

    mark = settings_birth_mark()
    roster = len(cache_registry._stamp_roster)
    instance = _UnrosteredSettings()

    cache_registry._stamp_settings(instance)

    assert len(cache_registry._stamp_roster) == roster
    assert settings_birth_mark() == mark
    assert not hasattr(instance, _EPOCH_STAMP_ATTR)


def test_a_held_recycle_group_with_one_hot_field_is_reported(caplog):
    class _PartlyHotSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PARTLYHOT_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        rebuilt: int = 1
        live: int = Field(default=2, json_schema_extra={"reload": "hot"})

    caplog.set_level(logging.ERROR, logger=_SWEEP_LOGGER)
    held, retired = _hold_through_a_reload(_PartlyHotSettings)

    found = _of_type(sweep_stale_settings(retired), _PartlyHotSettings)
    assert len(found) == 1
    assert "_PartlyHotSettings (epoch" in caplog.text
    assert held.live == 2


def test_a_held_hot_group_whose_every_field_changes_only_by_respawn_is_never_reported():
    class _EveryFieldPinnedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="EVERYFIELDPINNED_")

        rebuilt: int = Field(default=1, json_schema_extra={"reload": "recycle"})
        pinned: int = Field(default=2, json_schema_extra={"reload": "excluded"})

    held, retired = _hold_through_a_reload(_EveryFieldPinnedSettings)

    assert _of_type(sweep_stale_settings(retired), _EveryFieldPinnedSettings) == []
    assert held.pinned == 2


def test_a_held_recycle_group_nesting_a_hot_group_is_reported():
    class _HotChildSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="HOTCHILD_")

        flag: bool = True

    class _RecycleParentSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="RECYCLEPARENT_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        child: _HotChildSettings = Field(default_factory=_HotChildSettings)

    held, retired = _hold_through_a_reload(_RecycleParentSettings)

    assert len(_of_type(sweep_stale_settings(retired), _RecycleParentSettings)) == 1
    assert held.child.flag is True


def test_a_held_group_that_changes_only_by_respawn_through_a_keyed_accessor_is_never_reported(caplog):
    class _KeyedRespawnOnlySettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="KEYEDRESPAWNONLY_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        name: str = ""

    @keyed_settings_cache
    def accessor(name: str) -> _KeyedRespawnOnlySettings:
        return _KeyedRespawnOnlySettings(name=name)

    caplog.set_level(logging.ERROR, logger=_SWEEP_LOGGER)
    held = accessor("a")
    retired = advance_client_epoch()

    assert _of_type(sweep_stale_settings(retired), _KeyedRespawnOnlySettings) == []
    assert _sweep_reports(caplog, _KeyedRespawnOnlySettings) == []
    assert held.name == "a"
