"""Which functions of a made-up product its calls lead to, one case for each way a name is settled."""

from __future__ import annotations

import ast

import pytest
from _tree_support import write_tree

from _whole_repo_checks.call_graph import CallGraph, call_graph, is_forwarder

_NAME = "tai42_graph_sample"
_STEPS = """
def step(*_): ...

def namesake(*_): ...

def asked(): ...

def read_off(): ...

def make():
    def made(): ...
    return made

def renames():
    def renamed(): ...
    out = renamed
    return out

def annotates():
    def annotated(): ...
    out: object = annotated
    return out

def names_in_its_return():
    def named(): ...
    return (out := named)

def picks(flag):
    def first(): ...
    def second(): ...
    chosen = first if flag else second
    return chosen

def lists():
    def listed(): ...
    out = [listed]
    return out

def adds(more):
    def added(): ...
    return [added] + more

def adds_to_a_named_one(more):
    def held(): ...
    out = [held]
    return more + out

def unites(more):
    def united(): ...
    out = {"a": united} | more
    return out

def comprehends(names):
    def comprehended(): ...
    return {name: comprehended for name in names}

def loops_over_it():
    def looped(): ...
    return [one for one in (looped,)]

def yields_from():
    def yielded(): ...
    yield from (yielded,)

def gives_it_or_a_list_of_it(flag):
    def either(): ...
    return either if flag else [either]

def looks_up(key):
    def looked_up(): ...
    table = {"a": looked_up}
    return table.get(key)

def loops_over_values():
    def valued(): ...
    table = {"a": valued}
    return [one for one in table.values()]

def loops_over_items():
    def paired(): ...
    table = {"a": paired}
    return {key: one for key, one in table.items()}

def yields_each():
    def in_turn(): ...
    table = {"a": in_turn}
    for one in table.values():
        yield one

def loops_twice():
    def innermost(): ...
    return [inner for outer in ((innermost,),) for inner in outer]

def copies():
    def copied(): ...
    table = {"a": copied}
    return table.copy()["a"]

def keys():
    def key(): ...
    return {key: 1}

def gives_a_lambda():
    def inside(): ...
    return lambda: inside

def returns_twice(flag):
    def early(): ...
    def late(): ...
    if flag:
        return early
    return late

def nests():
    def middle():
        def deep(): ...
        return deep
    return middle

def asks_a_sibling():
    def kept(): ...
    def give(): return kept
    return give()

def keep(function): ...

def hands_on():
    def handed(): ...
    return keep(handed)

if keep:
    def written_twice():
        def one(): ...
        return one
else:
    def written_twice():
        def other(): ...
        return other
"""
_GIVEN = """
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .steps import asked

def __getattr__(name):
    from . import steps
    return getattr(steps, name)
"""
_MODULE = """
from __future__ import annotations

import contextlib
import functools
import json
from collections.abc import Callable
from logging import root
from typing import Any, Protocol

from tai42_contract.app import tai42_app

from {name} import steps
from {name}.steps import make, step

def namesake(): ...

TABLE = {{"first": step, "more": [("second", namesake)]}}
NESTED = {{"a": {{"b": step}}}}
MODULES = {{"one": steps}}
PAIRS = (("one", steps),)
LISTED = [steps]
FILLED: dict[str, Any] = {{}}
made = make()

def by_import(): step()
def by_module(): steps.step()
def by_an_import_in_it():
    from .steps import namesake
    namesake()
def by_a_table(key): TABLE[key]()
def by_a_table_it_asks(key): TABLE.get(key)()
def by_a_table_filled_later(key): FILLED[key].go()
def by_a_table_of_its_own(key):
    table = {{"first": step}}
    table[key]()
def by_a_loop():
    passes = (("one", step), ("two", namesake))
    for _name, run in passes:
        run()
def by_a_loop_over_values():
    for run in TABLE.values(): run()
def by_a_loop_over_items():
    for _key, run in TABLE.items(): run()
def by_a_part_of_an_item():
    for pair in TABLE.items(): pair[1]()
def by_a_comprehension_over_values(): return [run() for run in TABLE.values()]
def by_a_table_in_a_table(): NESTED["a"]["b"]()
def by_a_table_a_table_is_asked_for(): NESTED.get("a")["b"]()
def off_a_pair_a_loop_unpacks():
    for _name, module in PAIRS: module.read_off()
def off_an_item_a_loop_unpacks():
    for _name, module in MODULES.items(): module.read_off()
def off_a_pair_in_a_pair_a_loop_unpacks():
    for _at, (_name, module) in ((0, ("one", steps)),): module.read_off()
def off_a_pair_in_a_pair_it_unpacks():
    _at, (_name, module) = (0, ("one", steps))
    module.read_off()
def off_a_pair_a_comprehension_unpacks(): return [module.read_off() for _name, module in PAIRS]
def off_the_rest_of_what_it_unpacks():
    _first, *rest = (steps, steps)
    rest[0].read_off()
def off_a_loop_over_a_sum(more):
    for module in [steps] + more: module.read_off()
def off_an_entry_of_a_sum(more): ([steps] + more)[0].read_off()
def off_an_entry_of_a_union(more): (MODULES | more)["one"].read_off()
def off_an_entry_of_a_spread_table(): {{**MODULES}}["one"].read_off()
def off_a_loop_over_a_spread_list():
    for module in [*LISTED]: module.read_off()
def by_an_alias():
    run = step
    run()
def by_an_annotated_name():
    run: Callable[..., Any] = step
    run()
def by_a_walrus():
    if run := step:
        run()
def by_a_walrus_in_a_loop(names):
    if any((run := step) for _ in names):
        run()
def by_a_choice(flag): (step if flag else namesake)()
def by_a_comprehension(): return [run() for run in (step,)]
def by_what_a_comprehension_reads(): return [step for step in step()]
def beside_a_comprehension(names):
    wanted = [step for step in names]
    step(wanted)
def beside_a_lambda(names):
    names.sort(key=lambda step: step.at)
    step()
def beside_a_walrus_of_a_lambda(queue):
    queue.put(lambda: (run := step))
    run()
def in_the_test_of_a_comprehension(names): return [step for step in names if step()]
def in_the_test_of_a_second_loop(names): return [step for one in names for step in one if step()]
def in_the_key_of_a_comprehension(names): return {{step(): 1 for step in names}}
def in_the_innermost_scope(): return [(lambda step: step())(one) for step in (step,)]
def by_a_name_bound_to_itself():
    from .steps import namesake
    step = step or namesake
    step()
def by_what_a_with_enters():
    with step as run:
        run()
def by_a_default_of_a_lambda(queue): queue.put(lambda step=step(): step)
def on_the_parameter_of_a_lambda(names): names.sort(key=lambda one: one.go())
def on_the_value_a_lambda_gives():
    find = lambda: json.loads("")
    find().go()
UNLED = [lambda step: step(), [step() for step in ()]]
def by_a_nested_function():
    def inner(): ...
    inner()
def by_a_factory():
    run = make()
    run()
def by_what_a_factory_made(): made()
def by_a_parameter(step): step()
def by_a_hand_over(queue): queue.put(step)
def by_a_star(queue): queue.put(*[step])
def by_a_lambda(queue): queue.put(lambda: step())
def by_a_library(): json.dumps({{}})

def wrap(function):
    @functools.wraps(function)
    def wrapper(): ...
    return wrapper

@wrap
def decorated(): ...

def by_a_decorated_function(): decorated()

def hide(function):
    held = [function]
    def shown(): return held[0]()
    return shown

@hide
def hidden(): ...

def by_a_decorator_that_hides_it(): hidden()
def forwarder(): return step()
def by_a_forwarder(): forwarder()
def by_a_name_given_when_asked():
    from .given import asked
    asked()

def makes_one_that_repeats():
    def repeat(): repeat()
    return repeat
def by_one_that_repeats(): makes_one_that_repeats()()
def hands_over_and_returns(queue):
    def run(): ...
    queue.put(run)
    return run, None
def by_one_handed_over_too(queue): hands_over_and_returns(queue)
@contextlib.contextmanager
def lends():
    def lent(): ...
    yield lent
def by_one_it_lends():
    with lends() as run:
        run()
def only_hands_over(queue):
    def run(): ...
    return queue.put(run)
def by_one_it_keeps(queue): only_hands_over(queue)
def by_one_it_renames(): steps.renames()()
def by_one_it_annotates(): steps.annotates()()
def by_one_its_return_names(): steps.names_in_its_return()()
def by_one_it_picks(): steps.picks(True)()
def by_one_it_lists(): steps.lists()[0]()
def by_one_it_adds(): steps.adds([])[0]()
def by_one_it_adds_to_a_named_one(): steps.adds_to_a_named_one([])[0]()
def by_one_it_unites(): steps.unites({{}})["a"]()
def by_one_it_comprehends(): steps.comprehends("a")["a"]()
def by_one_it_loops_over(): steps.loops_over_it()[0]()
def by_one_it_yields_from(): next(steps.yields_from())()
def by_one_it_gives_or_lists(): steps.gives_it_or_a_list_of_it(True)()
def by_one_it_looks_up(): steps.looks_up("a")()
def by_one_it_takes_of_values(): steps.loops_over_values()[0]()
def by_one_it_takes_of_items(): steps.loops_over_items()["a"]()
def by_one_it_yields_in_turn(): next(steps.yields_each())()
def by_one_two_loops_take(): steps.loops_twice()[0]()
def by_one_a_copy_holds(): steps.copies()()
def by_a_key(): next(iter(steps.keys()))()
def by_what_its_lambda_gives(): steps.gives_a_lambda()()()
def by_one_of_two_returns(): steps.returns_twice(True)()
def by_one_a_nested_one_gives(): steps.nests()()()
def by_one_a_sibling_gives(): steps.asks_a_sibling()()
def by_one_it_hands_on(): steps.hands_on()
def by_one_of_two_definitions(): steps.written_twice()()
def keeps(holder):
    def kept(): ...
    holder.run = kept
def by_one_nothing_gives(holder): keeps(holder)

@tai42_app.lifecycle.on_startup
def at_startup(): ...

class Base:
    kept = None

    def __init__(self): ...
    def step(self): ...
    def go(self): ...
    @staticmethod
    def fixed(): ...
    @classmethod
    def of_class(cls): cls.fixed()
    def by_self(self): self.step()
    def by_what_it_keeps(self): self.kept.go()
    def by_an_attribute_it_lacks(self): self.lacks()

class Left(Base):
    def step(self): super().step()

class Right(Base):
    def step(self): ...

class Other:
    def go(self): ...
    def lacks(self): ...

class Mixin:
    def step(self): super().step()

class Mixed(Mixin, Base): ...

class Typed[T]:
    def step(self): ...

class Narrow(Typed[int]):
    def step(self): ...

class Answering:
    def __getattr__(self, name): ...

ANSWERING = Answering()

class Keeper:
    held = Right()
    def by_an_object_its_class_holds(self): self.held.go()
    def by_a_self_that_is_not_its_own(self, queue): queue.put(lambda self: self.go())

class Shape(Protocol):
    def go(self): ...

def shaped() -> Shape: ...
def based() -> Base: ...

def by_a_class(): Base()
def by_an_instance(): Right().step()
def by_an_annotated_function(): based().step()
def by_a_protocol(): shaped().go()
def by_an_unsettled_receiver(app): app.go()
def by_what_is_spread_into_a_list(app, queue): queue.put([*app.go])
def by_what_is_joined_to_a_list(app, queue): queue.put([step] + app.go)
def by_what_an_operator_makes(one, other): (one | other).go()
def by_the_app(): tai42_app.things.go()
def by_an_awaited_result(app): (await_ := app.found()).go()
def by_a_library_receiver(): json.go()
def by_a_library_it_imports():
    import json
    json.go()
def on_a_parameter_named_like_a_library(json): json.go()
def by_what_a_library_s_object_holds(): root.handlers.go()
def by_a_name_for_what_it_holds():
    held = root.handlers
    held.go()
def by_a_class_with_a_subscript(): Typed[int]().step()
def by_the_class_of_an_object(one): type(one).go()
def by_an_object_that_answers_any_name(): ANSWERING.go()

class Store:
    def __init__(self): step()
    def consume(self): self._check()
    def _check(self): ...

@functools.cache
def store() -> Store: return Store()

def guard(): ...
def pass_by(): ...
GUARDS = {{"first": guard}}
def surely(): guard()
def surely_in_two_steps(): surely()
def surely_or_nothing(flag): (guard if flag else None)()
def one_of_two(flag): (guard if flag else pass_by)()
def one_a_caller_gives(checker=None):
    run = checker or guard
    run()
def one_of_a_table(key): GUARDS[key]()
def one_of_a_library(flag): (guard if flag else json.dumps)()
def one_of_a_library_s_object(flag): (guard if flag else root.handlers)()
def one_known_by_its_name(app, flag): (guard if flag else app.go)()
def one_beside_a_lambda(flag): (guard if flag else lambda: None)()
def beside(): guard
def loop(): loop()
def around():
    def inner(): guard()
    return inner
def handler():
    tai42_app()
    store().consume()
    return [guard() for _ in ()]
"""


@pytest.fixture(scope="module")
def graph(tmp_path_factory: pytest.TempPathFactory) -> CallGraph:
    root = write_tree(
        tmp_path_factory.mktemp("graph"),
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers = ["plugins/*"]\n',
            "plugins/one/pyproject.toml": "",
            f"plugins/one/src/{_NAME}/__init__.py": _MODULE.format(name=_NAME),
            f"plugins/one/src/{_NAME}/steps.py": _STEPS,
            f"plugins/one/src/{_NAME}/given.py": _GIVEN,
        },
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(root / "plugins/one/src"))
        return call_graph(root)


def _ways(graph: CallGraph, function: str) -> set[str]:
    return {way.call.door.removeprefix(f"{_NAME}.") for way in graph.ways_into(f"{_NAME}.{function}")}


# The methods named ``go`` are of classes no source ties to one another: each has every way only its name tells.
_BY_NAME = {
    "by_a_table_filled_later",
    "Base.by_what_it_keeps",
    "by_a_protocol",
    "by_an_unsettled_receiver",
    "by_what_is_spread_into_a_list",
    "by_what_is_joined_to_a_list",
    "by_what_an_operator_makes",
    "by_the_app",
    "by_an_awaited_result",
    "on_the_parameter_of_a_lambda",
    "on_the_value_a_lambda_gives",
    "on_a_parameter_named_like_a_library",
    "by_a_name_for_what_it_holds",
    "Keeper.by_an_object_its_class_holds",
    "Keeper.by_a_self_that_is_not_its_own",
    "by_the_class_of_an_object",
    "by_an_object_that_answers_any_name",
    "one_known_by_its_name",
}


@pytest.mark.parametrize(
    ("function", "doors"),
    [
        (
            "steps.step",
            {
                "by_import",
                "by_module",
                "by_a_table",
                "by_a_table_it_asks",
                "by_a_table_of_its_own",
                "by_a_loop",
                "by_a_loop_over_values",
                "by_a_loop_over_items",
                "by_a_part_of_an_item",
                "by_a_comprehension_over_values",
                "by_a_table_in_a_table",
                "by_a_table_a_table_is_asked_for",
                "by_an_alias",
                "by_an_annotated_name",
                "by_a_walrus",
                "by_a_walrus_in_a_loop",
                "by_a_choice",
                "by_a_comprehension",
                "by_what_a_comprehension_reads",
                "beside_a_comprehension",
                "beside_a_lambda",
                "by_a_default_of_a_lambda",
                "by_a_hand_over",
                "by_a_star",
                "by_what_is_joined_to_a_list",
                "by_a_lambda",
                "Store.__init__",
                "by_a_forwarder",
            },
        ),
        ("steps.namesake", {"by_an_import_in_it", "by_a_name_bound_to_itself"}),
        (
            "namesake",
            {
                "by_a_table",
                "by_a_table_it_asks",
                "by_a_loop",
                "by_a_loop_over_values",
                "by_a_loop_over_items",
                "by_a_part_of_an_item",
                "by_a_comprehension_over_values",
                "by_a_choice",
            },
        ),
        ("by_a_nested_function.inner", {"by_a_nested_function"}),
        ("steps.make", {_NAME, "by_a_factory"}),
        ("steps.make.made", {_NAME, "by_a_factory", "by_what_a_factory_made"}),
        ("steps.renames.renamed", {"by_one_it_renames"}),
        ("steps.annotates.annotated", {"by_one_it_annotates"}),
        ("steps.names_in_its_return.named", {"by_one_its_return_names"}),
        ("steps.picks.first", {"by_one_it_picks"}),
        ("steps.picks.second", {"by_one_it_picks"}),
        ("steps.lists.listed", {"by_one_it_lists"}),
        ("steps.adds.added", {"by_one_it_adds"}),
        ("steps.adds_to_a_named_one.held", {"by_one_it_adds_to_a_named_one"}),
        ("steps.unites.united", {"by_one_it_unites"}),
        ("steps.comprehends.comprehended", {"by_one_it_comprehends"}),
        ("steps.loops_over_it.looped", {"by_one_it_loops_over"}),
        ("steps.yields_from.yielded", {"by_one_it_yields_from"}),
        ("steps.gives_it_or_a_list_of_it.either", {"by_one_it_gives_or_lists"}),
        ("steps.looks_up.looked_up", {"by_one_it_looks_up"}),
        ("steps.loops_over_values.valued", {"by_one_it_takes_of_values"}),
        ("steps.loops_over_items.paired", {"by_one_it_takes_of_items"}),
        ("steps.yields_each.in_turn", {"by_one_it_yields_in_turn"}),
        ("steps.loops_twice.innermost", {"by_one_two_loops_take"}),
        ("steps.copies.copied", set()),
        ("steps.keys.key", set()),
        ("steps.gives_a_lambda.inside", set()),
        ("steps.returns_twice.early", {"by_one_of_two_returns"}),
        ("steps.returns_twice.late", {"by_one_of_two_returns"}),
        ("steps.nests.middle.deep", {"by_one_a_nested_one_gives"}),
        ("steps.asks_a_sibling.kept", set()),
        ("steps.hands_on.handed", {"steps.hands_on"}),
        ("steps.written_twice.one", {"by_one_of_two_definitions"}),
        ("steps.written_twice.other", {"by_one_of_two_definitions"}),
        ("makes_one_that_repeats.repeat", {"makes_one_that_repeats.repeat", "by_one_that_repeats"}),
        ("hands_over_and_returns.run", {"hands_over_and_returns", "by_one_handed_over_too"}),
        ("lends.lent", {"by_one_it_lends"}),
        ("only_hands_over.run", {"only_hands_over"}),
        ("keeps.kept", set()),
        ("decorated", {"by_a_decorated_function"}),
        ("hidden", {"by_a_decorator_that_hides_it"}),
        ("steps.asked", {"by_a_name_given_when_asked"}),
        (
            "steps.read_off",
            {
                "off_a_pair_a_loop_unpacks",
                "off_an_item_a_loop_unpacks",
                "off_a_pair_in_a_pair_a_loop_unpacks",
                "off_a_pair_in_a_pair_it_unpacks",
                "off_a_pair_a_comprehension_unpacks",
                "off_the_rest_of_what_it_unpacks",
                "off_a_loop_over_a_sum",
                "off_an_entry_of_a_sum",
                "off_an_entry_of_a_union",
                "off_an_entry_of_a_spread_table",
                "off_a_loop_over_a_spread_list",
            },
        ),
        ("Base.__init__", {"by_a_class", "by_an_instance", "Keeper"}),
        ("Base.fixed", {"Base.of_class"}),
        ("Base.step", {"Base.by_self", "Left.step", "Mixin.step", "by_an_annotated_function"}),
        ("Left.step", {"Base.by_self", "by_an_annotated_function"}),
        ("Right.step", {"Base.by_self", "by_an_annotated_function", "by_an_instance"}),
        ("Mixin.step", {"Base.by_self", "by_an_annotated_function"}),
        ("Typed.step", {"by_a_class_with_a_subscript"}),
        ("Narrow.step", {"by_a_class_with_a_subscript"}),
        ("Other.go", _BY_NAME),
        ("Base.go", _BY_NAME),
        ("Other.lacks", set()),
    ],
)
def test_the_ways_into_a_function_are_the_calls_that_may_lead_to_it(
    graph: CallGraph, function: str, doors: set[str]
) -> None:
    assert _ways(graph, function) == doors


@pytest.mark.parametrize(
    ("source", "forwards"),
    [
        ("async def run(self, *given): return await self.step(*given)", True),
        ("def run():\n '''Says what it does.'''\n import json\n from . import step\n return step(json)", True),
        ("@staticmethod\ndef run(): return step()", True),
        ("@functools.cache\ndef run(): return step()", True),
        ("@operation(summary='Runs it.')\nasync def run(): return await step()", False),
        ("@tai42_app.lifecycle.on_startup\ndef run(): return step()", False),
        ("@app.get('/')\ndef run(): return step()", False),
        ("def run():\n given = 1\n return step(given)", False),
        ("def run():\n check()\n return step()", False),
        ("def run(): return step", False),
        ("def run(): return step() or None", False),
        ("def run(): step()", False),
        ("run = lambda: step()", False),
    ],
)
def test_a_forwarder_does_nothing_but_return_one_call(source: str, forwards: bool) -> None:
    assert is_forwarder(ast.parse(source).body[0]) == forwards


@pytest.mark.parametrize(
    ("start", "reached"),
    [
        ("handler", {"handler", "store", "Store.__init__", "steps.step", "Store.consume", "Store._check", "guard"}),
        ("around", {"around", "guard"}),
        ("loop", {"loop"}),
        ("beside", {"beside"}),
        ("by_a_hand_over", {"by_a_hand_over"}),
        ("by_an_unsettled_receiver", {"by_an_unsettled_receiver"}),
        ("around.inner", {"around.inner", "guard"}),
        ("gone", set()),
    ],
)
def test_a_function_reaches_what_it_surely_calls(graph: CallGraph, start: str, reached: set[str]) -> None:
    found = graph.reached_from([f"{_NAME}.{start}"])
    assert {name.removeprefix(f"{_NAME}.") for name in found} == reached


_SURE = {"guard", "surely", "surely_in_two_steps", "surely_or_nothing", "around", "around.inner", "handler"}


@pytest.mark.parametrize(
    ("goals", "sure"),
    [
        ({"guard"}, _SURE),
        ({"guard", "pass_by"}, _SURE | {"pass_by", "one_of_two"}),
    ],
)
def test_a_call_is_sure_only_where_all_it_may_stand_for_is_known(
    graph: CallGraph, goals: set[str], sure: set[str]
) -> None:
    found = graph.always_reaching({f"{_NAME}.{goal}" for goal in goals})
    assert {name.removeprefix(f"{_NAME}.") for name in found} == sure


@pytest.mark.parametrize(
    ("name", "registered"), [("at_startup", True), ("store", False), ("forwarder", False), ("gone", False)]
)
def test_a_registered_function_is_told_by_its_name(graph: CallGraph, name: str, registered: bool) -> None:
    assert graph.is_registered(f"{_NAME}.{name}") is registered


@pytest.mark.parametrize(
    ("name", "outermost"),
    [("around.inner", "around"), ("Store.consume", "Store.consume"), ("Store", None), ("gone", None)],
)
def test_the_outermost_function_around_a_name_is_found(graph: CallGraph, name: str, outermost: str | None) -> None:
    assert graph.outermost(f"{_NAME}.{name}") == (outermost and f"{_NAME}.{outermost}")
