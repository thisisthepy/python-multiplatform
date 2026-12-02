"""#443 S2 step B: a tuple holding class instances (design 4.3.2; agent proposal, leader approved 2026-12-03).

An element that is an instance is a reference to the same object: identity of the instance is kept, a change through
the tuple's element is seen through any other name. Red first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot

PROGRAM = """
import sys


class Box:
    __slots__ = ("v",)
    v: int

    def __init__(self, v: int) -> None:
        self.v = v


def bump(t: tuple[Box, int]) -> int:
    b: Box = t[0]
    b.v = b.v + t[1]
    return b.v


def main() -> None:
    n = int(sys.argv[1])
    b = Box(n)
    t = (b, 3)
    r = bump(t)
    c, k = t
    print(r, b.v, c.v, k, c is b, t[0] is b)
    ps: list[tuple[Box, int]] = [(b, 1), (Box(7), 2)]
    ps.append(t)
    tot = 0
    for x, m in ps:
        x.v = x.v + m
        tot = tot + x.v
    print(tot, b.v, len(ps))


if __name__ == "__main__":
    main()
"""


def test_a_tuple_holds_the_same_instances(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1"], ["4000000000"]])


CLS = "class B:\n    __slots__ = ('v',)\n    v: int\n\n    def __init__(self, v: int) -> None:\n        self.v = v\n\n\n"


@pytest.mark.parametrize("body", [
    "def f(i: int) -> int:\n    t = (B(i), i)\n    print(t)\n    return 0\n",
    "def f(i: int) -> bool:\n    t = (B(i), i)\n    u = (B(i), i)\n    return t < u\n",
    "def f(i: int) -> int:\n    ps: list[tuple[B, int]] = [(B(i), i)]\n    ps.sort()\n    return 0\n",
])
def test_a_tuple_with_an_instance_is_not_printed_or_ordered(tmp_path: Path, body: str):
    """The repr of an instance holds its address and ordering instances raises TypeError in CPython: refused."""
    with pytest.raises(aot.AotError):
        aot.generate(_write(tmp_path, CLS + body + "\n\ndef main() -> None:\n    print(f(1))\n\n\n"
                                                    "if __name__ == \"__main__\":\n    main()\n"))


RETURN = """
import sys


class Box:
    __slots__ = ("v",)
    v: int

    def __init__(self, v: int) -> None:
        self.v = v


def make(n: int) -> tuple[Box, int]:
    return (Box(n), n + 1)


def same(b: Box, n: int) -> tuple[Box, int]:
    t = (b, n)
    return t


def main() -> None:
    n = int(sys.argv[1])
    b, k = make(n)
    print(b.v, k)
    c, m = same(b, 5)
    c.v = c.v + m
    print(b.v, c is b)
    j = 0
    for i in range(3):
        d, j = make(i)
        b = d
    print(b.v, j)


if __name__ == "__main__":
    main()
"""


def test_a_returned_tuple_holds_the_same_instance(tmp_path: Path):
    """A tuple returned with an instance in it (#443 S2 step B): the caller gets the same object (a new reference
    through the out slot), created on the heap since it leaves the function."""
    _compare(tmp_path, RETURN, [["1"], ["4000000000"]])
