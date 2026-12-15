"""A neutral consumer of the read analysis: the typing it analyses programs under, and a listener that keeps every
read it is told."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from tai42_kit.utils.data.jq_reads import FunctionModel, ReadListener, SourceType
from tai42_kit.utils.data.jq_reads.paths import PathSegment
from tai42_kit.utils.data.jq_reads.schema_fields import DECLARED_TYPE_CATEGORY, FieldDecl, object_schema_facts
from tai42_kit.utils.data.jq_reads.values import ANY, Alt, Origin, Value

OBJECT = frozenset({"object"})
_ARRAY = frozenset({"array"})
_SCHEMA = object_schema_facts(
    {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "label": {"type": "string", "enum": ["low", "high"]},
            "items": {"type": "array"},
        },
    }
)


def _lookup_result(args: Sequence[PathSegment]) -> Value:
    return frozenset({Alt("string", None)})


def _lookup_reads(args: Sequence[PathSegment]) -> Mapping[str, PathSegment]:
    (key,) = args
    return {"table": key}


@dataclass(frozen=True)
class Panel:
    """A neutral consumer: ``.left`` and ``.right`` are its sources, ``.meta`` and ``.info`` typed fields it does not
    hand, ``.left.typed`` an object of declared fields, ``.right.list`` an array; ``lookup/1`` reads ``$table``."""

    document: bool = False
    closed: bool = True
    fields: Mapping[str, SourceType] = field(
        default_factory=lambda: {
            "left": SourceType(OBJECT),
            "right": SourceType(OBJECT, entries={"list": _ARRAY}),
            "meta": SourceType(OBJECT, source=False),
            "info": SourceType(OBJECT, source=False),
        }
    )
    variables: Mapping[str, SourceType] = field(default_factory=lambda: {"table": SourceType(OBJECT)})

    def field(self, origin: Origin) -> frozenset[str]:
        if origin == ("left", "typed"):
            return OBJECT
        declared = self.declaration(origin)
        return ANY if declared is None else frozenset({DECLARED_TYPE_CATEGORY[declared.type]})

    def element(self, origin: Origin) -> frozenset[str]:
        return OBJECT if origin == ("right", "list") else ANY

    def declaration(self, origin: Origin) -> FieldDecl | None:
        if origin[:2] == ("left", "typed") and len(origin) == 3 and isinstance(origin[2], str):
            return _SCHEMA.fields.get(origin[2])
        return None

    def function(self, name: str, arity: int) -> FunctionModel | None:
        return FunctionModel(_lookup_result, _lookup_reads) if (name, arity) == ("lookup", 1) else None


class Recorder(ReadListener):
    """Every key and reach it is told, in order."""

    def __init__(self) -> None:
        self.keys: list[tuple[Origin, str]] = []
        self.reaches: list[tuple[Origin, tuple[PathSegment, ...]]] = []

    def key(self, origin: Origin, key: str) -> None:
        self.keys.append((origin, key))

    def reach(self, origin: Origin, steps: tuple[PathSegment, ...]) -> None:
        self.reaches.append((origin, steps))
