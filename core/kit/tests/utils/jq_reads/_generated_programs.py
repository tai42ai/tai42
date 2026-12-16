"""Random programs of the analysed subset over a fixture with ``.left``, ``.right``, ``.meta``, ``.info`` and the
variables ``$x`` and ``$y``, and random prelude defs with the calls a program makes of them."""

import random

_KEYS = ("a", "b", "c", "d", "e", "f", "zz")


def random_program(rng: random.Random, depth: int, bound: tuple[str, ...]) -> str:
    """A random program of the analysed subset over the fixture (and a few forms outside it)."""
    key = rng.choice(_KEYS)
    leaves = [
        f".left.{key}",
        f'.left."{key}"',
        f'.left["{key}"]',
        f".right.{key}",
        ".meta.p",
        ".info.a",
        ".left",
        ".right",
        ".",
        "$x",
        "$y.s",
        ".meta | keys",
        ".info[]",
        "$y.t",
        "$y | keys",
        "$y[]",
        "$y[$x.p]",
        "($y | .s)",
        "1",
        '"s"',
        "null",
        f'getpath(["left","{key}"])',
        "..",
        ".left[]",
        ".left | keys",
    ]
    leaves.extend(f"${name}" for name in bound)
    if depth <= 0 or rng.random() < 0.25:
        return rng.choice(leaves)

    def sub(more: tuple[str, ...] = ()) -> str:
        return random_program(rng, depth - 1, bound + more)

    forms = [
        lambda: f"{sub()} | {sub()}",
        lambda: f"{sub()}, {sub()}",
        lambda: f"({sub()} // {sub()})",
        lambda: f"({sub()} + {sub()})",
        lambda: f"({sub()} == {sub()})",
        lambda: f"({sub()} and {sub()})",
        lambda: f"[{sub()}]",
        lambda: f"{{k: {sub()}}}",
        lambda: f"{{{rng.choice(_KEYS)}}}",
        lambda: "{left}",
        lambda: f"if {sub()} then {sub()} else {sub()} end",
        lambda: f"if {sub()} then {sub()} end",
        lambda: f"try {sub()} catch .",
        lambda: f"(try ({sub()}))",
        lambda: f"({sub()}) as $v{depth} | {sub((f'v{depth}',))}",
        lambda: f"reduce ({sub()}) as $r{depth} (0; . + 1)",
        lambda: f"reduce ({sub()}) as $r{depth} ({sub()}; .)",
        lambda: f"foreach ({sub()}) as $f{depth} (0; . + 1; [$f{depth}, .])",
        lambda: f"({sub()})?",
        lambda: f'"t\\({sub()})"',
        lambda: f"({sub()} | length)",
        lambda: f"({sub()} | tostring)",
        lambda: f"({sub()} | type)",
        lambda: f"({sub()} | tojson)",
        lambda: f"[{sub()} | .. ]",
        lambda: f"({sub()}).{rng.choice(_KEYS)}",
        lambda: f'({sub()})["{rng.choice(_KEYS)}"]',
        lambda: f"({sub()}) | .p",
        lambda: f"({sub()})[0]",
        lambda: f"({sub()} | keys)",
        lambda: f"[({sub()})[]?]",
        lambda: f"({sub()} | to_entries)",
        lambda: f"select({sub()})",
        lambda: f"(-({sub()}))",
        lambda: f".left | .{rng.choice(_KEYS)}, .{rng.choice(_KEYS)}",
        lambda: f"def g: {sub()}; g",
        lambda: f"(.left.{rng.choice(_KEYS)} |= 1)",
        lambda: f"({sub()} != {sub()})",
        lambda: f"(.left.{rng.choice(_KEYS)} = ({sub()}))",
        lambda: f"(({sub()}) | .{rng.choice(_KEYS)} |= ({sub()}))",
        lambda: f"(.{rng.choice(_KEYS)} += ({sub()}))",
        lambda: f'(if (.left.{rng.choice(_KEYS)} | type) == "array" then {sub()} else {sub()} end)',
        lambda: f'(.left.{rng.choice(_KEYS)} | if type != "array" then {sub()} else .[-1] end)',
    ]
    return rng.choice(forms)()


def random_prelude(rng: random.Random) -> tuple[str, list[str]]:
    """A prelude of generated defs (each may call the ones before it) and the calls a program can make to them."""
    defs: list[str] = []
    calls: list[str] = []
    for index in range(rng.randint(1, 3)):
        body = random_program(rng, 3, ())
        if calls and rng.random() < 0.5:
            body = f"({body}) | {rng.choice(calls)}"
        if rng.random() < 0.5:
            defs.append(f"def pd{index}: {body};")
            calls.append(f"pd{index}")
        else:
            defs.append(f"def pd{index}($p): $p as $q | {body};")
            calls.append(f"pd{index}(.left.{rng.choice(_KEYS)})")
    return "\n".join(defs) + "\n", calls
