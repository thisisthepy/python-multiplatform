"""#443 S2: searching a list of instances of a class with a user `__eq__`, and comparing two such lists (design 4.3.2;
agent proposal, not owner-confirmed).

CPython's list.__contains__ / index / count / remove call `PyObject_RichCompareBool(item, x, Py_EQ)`: the pair is
identical (`item is x`) and equal without a call, or `item.__eq__(x)` runs (the item first, so an `__eq__` that is not
symmetric shows which operand is which). `list == list` compares the lengths first (no call when they differ), then
each pair the same way. An AOT program does the same for a class whose `__eq__` is `def __eq__(self, other: C) -> bool`
(no subclass exists in the AOT mode, so no reflected-operand rule applies; a result that is not a bool is refused by
the lowering). Red first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot

CLASS = """
import sys


class C:
    n: int
    d: int

    def __init__(self, n: int, d: int) -> None:
        self.n = n
        self.d = d

    def __eq__(self, other: "C") -> bool:
        print("eq", self.n, self.d, other.n, other.d)
        return self.n == other.n + self.d

"""

PROGRAM = CLASS + """
def main() -> None:
    k = int(sys.argv[1])
    a = C(1, 0)
    b = C(2, 1)
    c = C(3, 0)
    xs: list[C] = [a, b, c]
    ys: list[C] = [a, C(1, 0), c]
    print(c in xs, a not in xs, C(k, 0) in xs, C(k, 1) not in xs)
    print(xs.index(c), xs.index(a), xs.count(C(k, 1)), xs.count(b))
    print(xs == ys, xs != ys, xs == xs, xs != xs)
    zs: list[C] = [a]
    print(xs == zs, xs != zs, zs == zs)
    e: list[C] = []
    print(a in e, e.count(a), e == e, e != zs)
    xs.remove(C(k, 1))
    print(len(xs))
    xs.remove(c)
    print(len(xs))
    xs.append(a)
    xs.remove(a)
    print(len(xs))
    xs.remove(C(99, 0))


if __name__ == "__main__":
    main()
"""


def test_a_search_of_a_list_calls_eq_as_cpython(tmp_path: Path):
    # (the last case ends in the ValueError of `remove`: the call order and the message are compared too)
    _compare(tmp_path, PROGRAM, [["0"], ["1"], ["2"], ["3"], ["50"]])


HOLDER = CLASS + """
class H:
    items: list[C]

    def __init__(self, items: list[C]) -> None:
        self.items = items

    def where(self, x: C) -> int:
        return self.items.index(x)

    def drop(self, x: C) -> None:
        self.items.remove(x)


def total(xs: list[C], x: C) -> int:
    return xs.count(x) + (10 if x in xs else 0)


def main() -> None:
    k = int(sys.argv[1])
    a = C(1, 0)
    b = C(2, 0)
    xs: list[C] = [a, b, a]
    h = H(xs)
    print(h.where(C(k, 0)), h.where(b))
    h.drop(C(k, 0))
    print(len(xs), total(xs, b), total(xs, C(k, 0)))
    if C(2, 0) in xs and not (C(7, 0) in xs):
        print("both")
    print(xs.index(C(k, 0)) if C(1, 0) in xs else -1)


if __name__ == "__main__":
    main()
"""


def test_a_list_held_by_a_field_or_a_parameter_is_searched_too(tmp_path: Path):
    _compare(tmp_path, HOLDER, [["1"], ["2"]])


def test_a_class_with_eq_that_is_only_defined_still_compiles(tmp_path: Path):
    _compare(tmp_path, CLASS + """
def main() -> None:
    a = C(1, 0)
    print(a.n + a.d)


if __name__ == "__main__":
    main()
""", [[]])


def _refused(tmp_path: Path, source: str) -> str:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return str(raised.value)


MAIN = "\n\ndef main() -> None:\n    print(f(1))\n\n\nif __name__ == \"__main__\":\n    main()\n"


def _cls(eq: str) -> str:
    return ("class C:\n    n: int\n\n    def __init__(self, n: int) -> None:\n        self.n = n\n\n" + eq)


@pytest.mark.parametrize("eq, words", [
    # not provably a bool, or the CPython fallbacks (NotImplemented, the reflected operand) could apply
    ("    def __eq__(self, other: object) -> bool:\n        return NotImplemented\n", "object"),
    ("    def __eq__(self, other):\n        return self.n == other.n\n", "__eq__"),
    ("    def __eq__(self, other: 'C'):\n        return self.n == other.n\n", "__eq__"),
    ("    def __eq__(self, other: 'C') -> int:\n        return self.n\n", "__eq__"),
    ("    def __eq__(self, other: 'C') -> bool:\n        return NotImplemented\n", "NotImplemented"),
    ("    def __eq__(self, other: 'C') -> bool:\n        return self.n\n", "bool"),
])
def test_an_eq_that_is_not_provably_a_bool_is_refused(tmp_path: Path, eq: str, words: str):
    body = _cls(eq) + "\n\ndef f(i: int) -> int:\n    xs: list[C] = [C(i)]\n    return xs.index(C(i))\n"
    assert words in _refused(tmp_path, body + MAIN)


@pytest.mark.parametrize("use, words", [
    ("a in (a, b)", "by identity before"),                  # (a == b of the instances: test_aot_str_methods.py)
    ("(a, 1) == (b, 1)", "by identity before"),
    ("a == 1", "not directly a condition"),
    ("xs < xs", "no order"),                                # lists of instances have no order
    ("xs <= xs", "no order"),
])
def test_other_uses_of_eq_stay_refused(tmp_path: Path, use: str, words: str):
    eq = "    def __eq__(self, other: 'C') -> bool:\n        return self.n == other.n\n"
    body = _cls(eq) + f"\n\ndef f(i: int) -> int:\n    a = C(i)\n    b = C(i)\n    xs: list[C] = [a, b]\n    print({use})\n    return 0\n"
    assert words in _refused(tmp_path, body + MAIN)
