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


def test_a_library_does_not_export_a_list_of_tuples_result_with_a_bool(tmp_path: Path):
    """A list of tuples crosses the library boundary one list per element (ABI version 7), but list[bool] does not,
    so a bool element is the named `aot/export` finding."""
    src = _write(tmp_path, "def f(n: int) -> list[tuple[int, bool]]:\n    return [(n, True)]\n\n\ndef g(n: int) -> int:\n    return n\n")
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


STR_FIELD = """
import sys


class Bag:
    __slots__ = ("words", "n")
    words: list[str]
    n: int

    def __init__(self, seed: list[str]) -> None:
        self.words = seed
        self.n = 0

    def add(self, w: str) -> None:
        ws: list[str] = self.words
        ws.append(w)
        self.n = self.n + len(w)

    def first(self) -> str:
        ws: list[str] = self.words
        return ws[0]


def main() -> None:
    ws = sys.argv[1].split(",")
    b = Bag(ws)
    b.add("tail")
    ws.append("alias")
    ws[0] = "head"
    f = b.first()
    got: list[str] = b.words
    print(got, ws, len(got), b.n, f)
    b.words = ["new"]
    got = b.words
    print(got, ws)


if __name__ == "__main__":
    main()
"""


def test_a_class_has_a_list_of_str_field(tmp_path: Path):
    """A `list[str]` field (#443 S2) holds the same list object: a change through the field or an alias is seen by
    the other, as in CPython."""
    _compare(tmp_path, STR_FIELD, [["a"], ["x,y,z"]])


TUPLE_FIELD = """
import sys


class Log:
    __slots__ = ("rows", "flags")
    rows: list[tuple[int, str]]
    flags: list[tuple[float, bool]]

    def __init__(self, rows: list[tuple[int, str]]) -> None:
        self.rows = rows
        self.flags = [(0.5, True)]

    def add(self, n: int, w: str) -> None:
        rs: list[tuple[int, str]] = self.rows
        rs.append((n, w))
        fs: list[tuple[float, bool]] = self.flags
        fs.append((n * 0.25, n % 2 == 0))

    def total(self) -> int:
        rs: list[tuple[int, str]] = self.rows
        t = 0
        for n, _ in rs:
            t = t + n
        return t


def main() -> None:
    ns = [int(t) for t in sys.argv[1].split(",")]
    ps: list[tuple[int, str]] = []
    for n in ns:
        ps.append((n, str(n)))
    g = Log(ps)
    g.add(7, "seven")
    ps.append((1, "alias"))
    t = g.total()
    got: list[tuple[int, str]] = g.rows
    fs: list[tuple[float, bool]] = g.flags
    print(got, ps, t, fs)
    g.rows = [(2, "new")]
    got = g.rows
    print(got, ps)


if __name__ == "__main__":
    main()
"""


def test_a_class_has_a_list_of_tuples_field(tmp_path: Path):
    """A `list[tuple[...]]` field (#443 S2) is one list field per element: the same list objects, so a change through
    the field or an alias is seen by the other."""
    _compare(tmp_path, TUPLE_FIELD, [["1"], ["3,1,2"], ["4000000000,-7"]])


def test_a_list_of_tuples_field_used_directly_is_named(tmp_path: Path):
    src = _write(tmp_path, "class C:\n    __slots__ = ('ps',)\n    ps: list[tuple[int, str]]\n\n"
                           "    def __init__(self, ps: list[tuple[int, str]]) -> None:\n        self.ps = ps\n\n"
                           "    def n(self) -> int:\n        return len(self.ps)\n\n\n"
                           "def main() -> None:\n    c = C([(1, 'a')])\n    print(c.n())\n\n\n"
                           "if __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert "read by binding it to a local name" in str(raised.value)


DISPLAY_ARG = """
import sys


def total(ps: list[tuple[int, str]], extra: int) -> int:
    t = extra
    for n, w in ps:
        t = t + n + len(w)
    ps.append((t, "end"))
    return t


def main() -> None:
    n = int(sys.argv[1])
    w = sys.argv[2]
    print(total([(n, w), (2, "bb")], 1))
    e: list[tuple[int, str]] = []
    r = total(e, n)
    print(r, e)
    t = total([(n * 2, w + w)], 0)
    print(t)


if __name__ == "__main__":
    main()
"""


def test_a_list_of_tuples_display_is_passed_directly(tmp_path: Path):
    """`f([(n, w), ...])` (#443 S2): the display is a new list, passed as its element lists."""
    _compare(tmp_path, DISPLAY_ARG, [["1", "a"], ["4000000000", "xyz"]])


def test_a_display_argument_with_a_call_item_is_named(tmp_path: Path):
    src = _write(tmp_path, "def g(n: int) -> int:\n    return n\n\n\n"
                           "def f(ps: list[tuple[int, str]]) -> int:\n    return len(ps)\n\n\n"
                           "def main() -> None:\n    print(f([(g(1), 'a')]))\n\n\n"
                           "if __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert "may raise or call" in str(raised.value)
