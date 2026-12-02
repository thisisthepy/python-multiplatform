"""#443 S2 step A: nested tuples split recursively (design 4.3.2; agent proposal, leader approved 2026-12-03).

A tuple held in a tuple has no identity in the accepted subset (`is` stays refused), so `tuple[int, tuple[int, str]]`
is one local per leaf; indexing, printing, comparing, unpacking, passing and returning keep CPython's results. Red first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from test_aot_tier_s2a import TUPLE_MAIN
from typedpython import aot

PROGRAM = """
import sys


def make(n: int, w: str) -> tuple[int, tuple[int, str]]:
    return (n, (n * 2, w))


def inner(t: tuple[int, tuple[int, str]]) -> tuple[int, str]:
    return t[1]


def main() -> None:
    n = int(sys.argv[1])
    w = sys.argv[2]
    t = make(n, w)
    print(t, len(t), t[1], t[1][1])
    u: tuple[int, tuple[int, str]] = (n, (n * 2, w))
    z = w + "z"
    v = (n * 2, z)
    k = (n * 2, w)
    print(t == u, t < (n, v), k in (t[1], (0, "")))
    a, (b, c) = t
    print(a, b, c)
    i = inner(t)
    e = t[1]
    print(i, f"{t}", e, e == i)


if __name__ == "__main__":
    main()
"""


def test_a_nested_tuple_keeps_cpython_results(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1", "a"], ["4000000000", "xy"]])


def test_is_between_nested_tuples_is_refused(tmp_path: Path):
    src = _write(tmp_path, "def f(i: int) -> bool:\n    t = (i, (i, 'a'))\n    u = t[1]\n    return u is t[1]\n"
                 + TUPLE_MAIN)
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert "object identity" in str(raised.value)


@pytest.mark.parametrize("body, words", [
    ("def f(i: int) -> bool:\n    x = i * 0.5\n    t = (1, (x, 2))\n    u = (1, (x, 2))\n    return t == u\n", "aot/identity"),
    ("def f(i: int) -> int:\n    ps: list[tuple[int, tuple[int, str]]] = []\n    return 0\n", "a list of tuples holds"),
    ("def f(i: int) -> bool:\n    t = (i, (i, 'a'))\n    return t == (i, i, 'a')\n", "different structures"),
])
def test_a_nested_tuple_use_with_another_result_is_refused(tmp_path: Path, body: str, words: str):
    """What could answer differently from CPython is refused with the reason (leader 2026-12-03), never changed."""
    src = _write(tmp_path, body + TUPLE_MAIN)
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert words in str(raised.value)
