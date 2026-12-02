"""#443 S2 step C: variable-length tuples `tuple[T, ...]` (design 4.3.2; agent proposal, leader approved 2026-12-03).

A `tuple[T, ...]` is an immutable list of T in the AOT program: never changed, so sharing one list between aliases
is exact, and it prints, compares and concatenates as CPython's tuple does. Red first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from test_aot_tier_s2a import TUPLE_MAIN
from typedpython import aot

PROGRAM = """
import sys


def evens(xs: list[int]) -> tuple[int, ...]:
    out: list[int] = []
    for x in xs:
        if x % 2 == 0:
            out.append(x)
    return tuple(out)


def total(t: tuple[int, ...]) -> int:
    s = 0
    for v in t:
        s = s + v
    return s


def main() -> None:
    xs = [int(a) for a in sys.argv[1].split(",")]
    t = evens(xs)
    xs.append(100)
    u: tuple[int, ...] = tuple(xs)
    print(t, len(t), total(t), u)
    one: tuple[int, ...] = (7,)
    print(one, t[:1], u[1:3], t + one, 4 in u, t == evens(xs), t < u)
    ws: tuple[str, ...] = ("a", "b")
    bs: tuple[bool, ...] = (len(xs) > 2,)
    print(ws, f"{ws}", str(ws), u[-1], bs, repr(bs))


if __name__ == "__main__":
    main()
"""


def test_a_variable_length_tuple_keeps_cpython_results(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1"], ["2,3,4"], ["4000000000,8,-2"]])


@pytest.mark.parametrize("body, words", [
    ("def f(i: int) -> bool:\n    t: tuple[int, ...] = (i, 2)\n    u = t\n    return u is t\n", "identity"),
    ("def f(i: int) -> bool:\n    t: tuple[int, ...] = (i, 2)\n    xs = [i, 2]\n    return t == xs\n", "list"),
    ("def f(i: int) -> bool:\n    t: tuple[float, ...] = (i * 0.5, 2.0)\n    u: tuple[float, ...] = (i * 0.5,)\n"
     "    return t == u\n", "identity"),
    ("def g(xs: list[int]) -> int:\n    xs.append(1)\n    return 0\n\n\n"
     "def f(i: int) -> int:\n    xs = [i]\n    t: tuple[int, ...] = tuple(xs)\n    print(g(xs), t[0:5])\n    return 0\n",
     "bind the call's value"),
])
def test_a_variable_length_tuple_use_with_another_result_is_refused(tmp_path: Path, body: str, words: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, body + TUPLE_MAIN))
    assert words in str(raised.value)
