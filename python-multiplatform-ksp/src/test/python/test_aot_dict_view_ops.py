"""#443 S2: what a dict view (keys(), values(), items()) has beyond a loop, a search and a repr (design 4.3.2; agent
proposal, not owner-confirmed): list() and sorted() of a view, dict(d.items()), the set operators and the comparisons
of a keys() view, `==` / `!=` of two items() views. Every result is compared with CPython's; what an AOT program
cannot reproduce exactly stays a compile refusal. Red first."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from test_aot_tier_s2a import TUPLE_MAIN
from typedpython import aot

LISTS = """
import sys


def main() -> None:
    d: dict[str, int] = {}
    n: dict[int, str] = {}
    for w in sys.argv[1].split(","):
        d[w] = len(w)
        n[len(w) * 7 - 3] = w
    ks = list(d.keys())
    vs = list(d.values())
    its = list(d.items())
    print(ks, vs, its)
    sk = sorted(d.keys())
    sv = sorted(d.values())
    sn = sorted(n.keys(), reverse=True)
    nv = list(n.values())
    print(sk, sv, sn, nv)
    again = list(d.keys())
    print(again, len(again))
    c = dict(d.items())
    c["added"] = 1
    print(c, d, c == d)
    items = n.items()
    m = dict(items)
    m[0] = "zero"
    print(m, n)


if __name__ == "__main__":
    main()
"""


def test_list_sorted_and_dict_of_a_view_keep_cpython_results(tmp_path: Path):
    _compare(tmp_path, LISTS, [["a"], ["b,a,ab"], ["zz,y,xxx,w,zz"]])


SETOPS = """
import sys


def main() -> None:
    d: dict[str, int] = {}
    e: dict[str, str] = {}
    for w in sys.argv[1].split(","):
        d[w] = len(w)
        e[w + "x"] = w
    e["a"] = "z"
    s: set[str] = {"a", "b", "zz"}
    print(len(d.keys() & s), len(d.keys() | e.keys()), len(s - d.keys()), len(d.keys() ^ s), len(d.keys() - e.keys()))
    both = d.keys() & s
    either = s | d.keys()
    only = d.keys() - s
    print("a" in both, "a" in either, "b" in only, len(both), len(either), len(only))
    print(d.keys() == s, d.keys() != s, d.keys() <= s, d.keys() < e.keys(), s >= d.keys(), d.keys() == d.keys())
    print(d.keys() & e.keys() == s, d.keys() >= e.keys(), d.keys() > s)
    r = d.keys() & s
    r.add("new")
    print(len(r), "new" in r, "new" in d)
    ks = d.keys()
    d["late"] = 1
    print(len(ks | s), ks == s, ks == {"late"} | e.keys())
    f = d.copy()
    print(d.items() == f.items(), d.items() != f.items())
    f["q"] = 1
    print(d.items() == f.items(), d.items() != f.items())
    f.pop("q")
    f["a"] = 99
    print(d.items() == f.items(), d.keys() == f.keys())
    empty: dict[str, int] = {}
    print(empty.keys() == set(), empty.items() == empty.items(), empty.keys() | s == s)


if __name__ == "__main__":
    main()
"""


def test_keys_set_operators_and_comparisons_keep_cpython_results(tmp_path: Path):
    _compare(tmp_path, SETOPS, [["a"], ["b,a,ab"], ["zz,a,b"], ["zz,y,xxx,w"]])


INTS = """
import sys


def main() -> None:
    n: dict[int, bool] = {}
    t: dict[tuple[int, str], int] = {}
    for i, w in enumerate(sys.argv[1].split(",")):
        n[i * 2] = i % 2 == 0
        t[(i, w)] = i
    s: set[int] = {0, 3, 4}
    print(len(n.keys() & s), len(n.keys() | s), len(s ^ n.keys()), n.keys() == s, s <= n.keys())
    u: set[tuple[int, str]] = {(0, "a"), (1, "b")}
    print(len(t.keys() & u), len(t.keys() - u), t.keys() == u, u <= t.keys())
    b: dict[bool, int] = {True: 1}
    sb: set[bool] = {True}
    print(b.keys() == sb, len(b.keys() | sb))


if __name__ == "__main__":
    main()
"""


def test_keys_operators_of_int_and_tuple_keys_keep_cpython_results(tmp_path: Path):
    _compare(tmp_path, INTS, [["a"], ["a,b"], ["a,b,c,d,e"]])


@pytest.mark.parametrize("body, words", [
    # a values() view compares by identity in CPython, which an AOT program does not have
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    return d.values() == d.values()\n", "values()"),
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    e: dict[str, int] = {'a': i}\n"
     "    return d.values() != e.values()\n", "values()"),
    # items() has the set operators too (the items are tuples), which are not here yet
    ("def f(i: int) -> int:\n    d: dict[str, int] = {'a': i}\n    e: dict[str, int] = {'a': i}\n"
     "    x = d.items() & e.items()\n    return len(x)\n", "items()"),
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    e: dict[str, int] = {'a': i}\n"
     "    return d.items() <= e.items()\n", "items()"),
    # a keys() view is not equal to a dict in CPython (NotImplemented both ways), a different key type is not a set
    # of these keys here
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    e: dict[str, int] = {'a': i}\n"
     "    return d.keys() == e\n", "set"),
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    s: set[int] = {i}\n    return d.keys() == s\n",
     "invariant"),
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    e: dict[int, int] = {i: i}\n"
     "    return d.keys() == e.keys()\n", "invariant"),
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    e: dict[str, float] = {'a': 1.0}\n"
     "    return d.items() == e.items()\n", "does not do"),
    ("def f(i: int) -> bool:\n    d: dict[str, float] = {'a': 1.0}\n    return d.items() == d.items()\n", "identity"),
    # dict() of keys() or values() is not a dict of pairs; sorted() of items() sorts tuples
    ("def f(i: int) -> int:\n    d: dict[str, int] = {'a': i}\n    return len(dict(d.keys()))\n", "dict()"),
    ("def f(i: int) -> int:\n    d: dict[str, int] = {'a': i}\n    return len(dict(d.values()))\n", "dict()"),
    ("def f(i: int) -> int:\n    d: dict[str, int] = {'a': i}\n    x = sorted(d.items())\n    return len(x)\n",
     "sorts"),
    # an operand that calls could change the dict between the view's creation and the operator
    ("def g(d: dict[str, int]) -> set[str]:\n    d['z'] = 1\n    return {'a'}\n\n\n"
     "def f(i: int) -> int:\n    d: dict[str, int] = {'a': i}\n    x = d.keys() | g(d)\n    return len(x)\n", "call"),
])
def test_what_a_view_cannot_do_exactly_stays_refused(tmp_path: Path, body: str, words: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, body + TUPLE_MAIN))
    assert words in str(raised.value)
