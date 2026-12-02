"""#443 S2: a function returns a list of tuples (design 4.3.2; agent proposal, not owner-confirmed).

A `list[tuple[...]]` is one list per element position inside the AOT program, so returning one returns every element
list, each the same list object CPython would return: an alias the caller holds is the callee's list, and a change
through either is seen through the other. Red first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot

PROGRAM = """
import sys


def build(ns: list[int], ws: list[str]) -> list[tuple[int, str]]:
    ps: list[tuple[int, str]] = []
    for i in range(len(ns)):
        ps.append((ns[i], ws[i % len(ws)]))
    return ps


def same(ps: list[tuple[int, str]]) -> list[tuple[int, str]]:
    ps.append((0, "same"))
    return ps


def pick(ps: list[tuple[int, str]], qs: list[tuple[int, str]], first: bool) -> list[tuple[int, str]]:
    if first:
        return ps
    return qs


def display(n: int) -> list[tuple[float, int]]:
    return [(n * 0.5, n), (1.5, -n)]


def again(ns: list[int], ws: list[str]) -> list[tuple[int, str]]:
    return build(ns, ws)


def joined(ps: list[tuple[int, str]], qs: list[tuple[int, str]]) -> list[tuple[int, str]]:
    return ps + qs


def big(n: int) -> list[tuple[int, str]]:
    ps: list[tuple[int, str]] = [(n, "n")]
    ps.append((n * n * n * n, "n**4"))
    return ps


def main() -> None:
    ns = [int(t) for t in sys.argv[1].split(",")]
    ws = sys.argv[2].split(",")
    ps = build(ns, ws)
    print(ps, len(ps))
    qs = same(ps)
    qs.append((9, "alias"))
    print(ps)
    print(qs)
    one = [(7, "x")]
    rs = pick(ps, one, len(ns) > 2)
    rs.pop()
    print(ps, rs)
    ds = display(len(ns))
    for a, b in ds:
        print(a, b)
    ps = build(ns, ["z"])
    print(ps, qs)
    xs = again(ns, ws)
    ys = joined(xs, ps)
    xs.append((1, "after"))
    print(xs, ys, len(ys))
    zs = big(ns[0])
    print(zs)


if __name__ == "__main__":
    main()
"""


def test_a_list_of_tuples_is_returned_as_the_same_list(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1", "a"], ["3,1,2", "b,a"], ["5,5,5,2,8", "x,y,z"],
                                     ["4000000000,-7", "big"]])


def test_a_library_does_not_export_a_list_of_tuples_result(tmp_path: Path):
    """The library boundary keeps the signature as written: a list of tuples does not cross it (`aot/export`)."""
    src = _write(tmp_path, "def f(n: int) -> list[tuple[int, str]]:\n    return [(n, 'a')]\n\n\ndef g(n: int) -> int:\n    return n\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate_library(src, exports=["f", "g"], prefix="tl")
    assert "aot/export" in str(raised.value)
    aot.generate_library(src, exports=["g"], prefix="tl")


def test_a_list_of_tuples_result_used_as_an_operand_is_named(tmp_path: Path):
    src = _write(tmp_path, "def f(n: int) -> list[tuple[int, str]]:\n    return [(n, 'a')]\n\n\n"
                           "def main() -> None:\n    print(f(1))\n\n\nif __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert "bind the call's value to a name first" in str(raised.value)


METHOD_PARAMS = """
import sys


class Acc:
    __slots__ = ("total", "names")
    total: int
    names: str

    def __init__(self, seed: list[tuple[int, str]]) -> None:
        self.total = 0
        self.names = ""
        self.take(seed)

    def take(self, ps: list[tuple[int, str]]) -> None:
        for n, w in ps:
            self.total = self.total + n
            self.names = self.names + w
        ps.append((self.total, "seen"))


def main() -> None:
    ns = [int(t) for t in sys.argv[1].split(",")]
    ps: list[tuple[int, str]] = []
    for n in ns:
        ps.append((n, str(n)))
    a = Acc(ps)
    a.take(ps)
    print(a.total, a.names, ps)


if __name__ == "__main__":
    main()
"""


def test_a_method_takes_a_list_of_tuples(tmp_path: Path):
    """A list of tuples parameter of a method and of `__init__` is split as a module function's (#443 S2): the call
    passes the element lists, so a change in the method is seen by the caller."""
    _compare(tmp_path, METHOD_PARAMS, [["1"], ["3,1,2"], ["4000000000,-7"]])


BOOL_ELEMENTS = """
import sys


def flags(ns: list[int]) -> list[tuple[int, bool]]:
    ps: list[tuple[int, bool]] = []
    for n in ns:
        ps.append((n, n % 2 == 0))
    return ps


def count(ps: list[tuple[int, bool]]) -> int:
    c = 0
    for n, even in ps:
        if even:
            c = c + n
    return c


def main() -> None:
    ns = [int(t) for t in sys.argv[1].split(",")]
    ps = flags(ns)
    ps.append((99, True))
    c = count(ps)
    print(ps, len(ps), c)
    a, b = ps[0]
    print(a, b, ps[-1][1], (3, False) in ps)


if __name__ == "__main__":
    main()
"""


def test_a_list_of_tuples_has_a_bool_element(tmp_path: Path):
    """`list[tuple[..., bool]]` (#443 S2): the bool element list is a list[bool], printed as True and False."""
    _compare(tmp_path, BOOL_ELEMENTS, [["1"], ["3,1,2"], ["4,4,-7,0"]])
