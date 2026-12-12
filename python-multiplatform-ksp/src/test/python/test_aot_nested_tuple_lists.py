"""#443 S2: a list of nested tuples (design 4.3.2; agent proposal, not owner-confirmed).

A list of `tuple[int, tuple[int, str]]` is split as a list of tuples is, recursively: one element list per leaf
(`ps__0`, `ps__1__0`, `ps__1__1`). Red first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from test_aot_tier_s2a import TUPLE_MAIN
from typedpython import aot

PROGRAM = """
import sys


def total(ps: list[tuple[int, tuple[int, str]]]) -> int:
    s = 0
    for a, (b, w) in ps:
        s = s + a * b + len(w)
    return s


def main() -> None:
    ns = [int(a) for a in sys.argv[1].split(",")]
    ps: list[tuple[int, tuple[int, str]]] = []
    for n in ns:
        ps.append((n, (n % 3, str(n))))
    print(ps, len(ps))
    print(total(ps))
    p = ps[0]
    print(p, p[1], p[1][1])
    ps.sort()
    print(ps)
    for t in ps:
        print(t[0], t[1][0])
    a0 = ns[0]
    m = a0 % 3
    w = str(a0)
    print((a0, (m, w)) in ps, (a0, (m, "x")) in ps, p in ps, ps.count(p), ps.index(p))


if __name__ == "__main__":
    main()
"""


def test_a_list_of_nested_tuples_keeps_cpython_results(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1"], ["3,1,4,1,5"], ["4000000000,-2,7"]])


MORE = """
import sys


def make(n: int) -> list[tuple[int, tuple[int, str]]]:
    ps: list[tuple[int, tuple[int, str]]] = []
    for i in range(n):
        ps.append((i, (n - i, str(i))))
    return ps


def main() -> None:
    ns = [int(a) for a in sys.argv[1].split(",")]
    ps: list[tuple[int, tuple[int, str]]] = [(9, (1, "a"))]
    for n in ns:
        ps.insert(0, (n, (n % 2, str(n))))
    q = ps.pop()
    print(q, ps)
    ps[0] = q
    qs = ps + [(5, (5, "e"))]
    z = qs[-1]
    print(qs == ps, ps == ps[:], z, len(qs))
    ps.remove(q)
    ps.reverse()
    print(ps)
    for t in ps:
        k, (m, w) = t
        print(k, m, w)
    rs = make(len(ns))
    rs.sort(reverse=True)
    es = make(0)
    print(rs, es)


if __name__ == "__main__":
    main()
"""


def test_a_list_of_nested_tuples_changes_as_cpython(tmp_path: Path):
    _compare(tmp_path, MORE, [["1"], ["3,1,4"], ["-7,4000000000"]])


@pytest.mark.parametrize("body, words", [
    ("def f(i: int) -> int:\n    ps = [(i, (i, 'a'))]\n    print(ps[0])\n    return 0\n", "bind it to a name first"),
    ("def f(i: int) -> int:\n    ps = [(i, (i, 'a'))]\n    return ps[0][1][0]\n", "bind it to a name first"),
    ("def f(i: int) -> bool:\n    ps = [(i, (i * 0.5, 'a'))]\n    t = (i, (0.5, 'a'))\n    return t in ps\n",
     "identity"),
    ("def f(i: int) -> int:\n    ps = [(i, (i * 0.5, 'a'))]\n    ps.sort()\n    return 0\n", "float"),
])
def test_a_list_of_nested_tuples_use_with_another_result_is_refused(tmp_path: Path, body: str, words: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, body + TUPLE_MAIN))
    assert words in str(raised.value)
