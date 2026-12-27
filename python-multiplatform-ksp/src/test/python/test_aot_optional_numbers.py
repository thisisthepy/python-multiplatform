"""#443: `int | None`, `float | None` and `bool | None` in the AOT mode (typedpython/optionals.py)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot, optionals

PROGRAM = r'''import sys


class Box:
    best: int | None
    ratio: float | None

    def __init__(self, best: int | None = None) -> None:
        self.best = best
        self.ratio = None

    def add(self, v: int) -> None:
        b = self.best
        if b is None or v > b:
            self.best = v

    def get(self) -> int | None:
        return self.best


def find(xs: list[int], v: int, start: int | None = None) -> int | None:
    lo = start or 0
    for i in range(lo, len(xs)):
        if xs[i] == v:
            return i
    return None


def ratio(a: int, b: int) -> float | None:
    return None if b == 0 else a / b


def flag(n: int) -> bool | None:
    if n == 0:
        return None
    return n > 0


def largest(xs: list[int]) -> int | None:
    best = None
    for x in xs:
        if best is None or x > best:
            best = x
    return best


def count() -> int:
    n: int | None = 0
    k = 0
    while n is not None:
        n += 2 ** 40
        k += 1
        if n > 2 ** 66:
            n = None
    return k


def main() -> None:
    l123 = [1, 2, 3]
    l1 = [1]
    l7 = [7]
    l9 = [3, 9, 2]
    l0: list[int] = []
    at = find(l123, 2)
    if at is not None:
        print(at + 1, at, -at, f"{at} {at + 2}")
    print(find(l1, 5), find(l1, 1) is None, find(l1, 1) == 0, find(l1, 1) != None)
    at = None
    print(at)
    at = 2 ** 70
    b = Box()
    print(b.get(), b.best, str(b.best) + "|", f"{b.best!r}{b.ratio}")
    b.add(4)
    b.add(3)
    print(b.get(), b.best, at, sep="-")
    bb = b.best
    if bb is not None and bb > 3:
        print("more", bb * 2)
    c = 1 if len(str(at)) > 3 else None
    while c is not None:
        c = None if c > 3 else c + 1
    print(c, ratio(1, 0), ratio(1, 3), flag(0), flag(1), flag(-1))
    r = ratio(4, 2)
    if r:
        print("r", r, r == 2.0, r != 2.0)
    z = find(l7, 7)
    if z:
        print("no")
    if not z:
        print("zero", z == 0, 0 == z, z == find(l7, 7), z == at, z != at)
    print(largest(l9), largest(l0), count(), Box(5).best, Box(best=6).get(), find(l123, 1, 1), find(l1, 1, start=0))
    f = flag(1)
    if f:
        print("f")
    if at is None:
        sys.exit(1)
    print(at % 1000, bool(z), bool(at), [v for v in range(5) if v == find(l9, 9)])


if __name__ == "__main__":
    main()
'''

SHAPES = r'''class Node:
    size: None | int
    next: "Node | None"

    def __init__(self, size: "int | None") -> None:
        self.size = size
        self.next = None

    def grow(self, by: int = 1, top: float | None = None) -> bool:
        s = self.size
        if s is None:
            self.size = by
            return False
        if top is not None and s + by > top:
            return False
        self.size = s + by
        return True


def pick(a: int | None, b: None | int, c: bool | None = None) -> int | None:
    if a is None and b is None:
        return None
    if a is None or (b is not None and b > a):
        return b
    return a if c or c is None else -a


def total(n: Node | None) -> int | None:
    t: int | None = None
    cur = n
    while cur is not None:
        s = cur.size
        if s is not None:
            t = s if t is None else t + s
        cur = cur.next
    return t


def noisy(n: int) -> int | None:
    print("noisy", n)
    return n if n > 0 else None


def steps(n: int) -> str:
    out = ""
    last: int | None = None
    for i in range(n):
        if last is not None and last == i - 1:
            out += f"{last}<{i} "
        elif last is None:
            out += "first "
        last = i if i % 3 else None
    return out


def main() -> None:
    a = Node(None)
    b = Node(4)
    a.next = b
    print(total(a), total(None), a.grow(), a.grow(5, 6.5), a.grow(5, top=6.5), a.size, total(a), b.grow(top=None), b.size)
    for x in range(1, 6, 4):
        print(pick(x, None), pick(None, x), pick(3, x, False), pick(3, x, True), pick(None, None))
    print(noisy(1) == noisy(2), noisy(0) is None, 2 != noisy(2), noisy(3) != 3)
    print(steps(8))
    v = noisy(4)
    w = v
    v = None
    print(v, w, (w or 9) + (v or 9))
    assert w, "w"
    try:
        assert v, "v is None"
    except AssertionError as e:
        print("assert", e, v)
    big = noisy(3) if w == 4 else None
    if big is not None:
        big *= 10 ** 30
        big -= 1
    print(big, repr(big), len(str(big)), "\u00e9\u4e2d", f"\u00e9{big!r}|{ big }|{w!s}")
    k = 0
    m: float | None = 0.5
    while m is not None and m != 0.0625:
        m /= 2
        k += 1
    print(m == 1, 0 == m, m != 2, end=";")
    print(k, m, -0.0 == m, not m, None == m, None != v)


if __name__ == "__main__":
    main()
'''

REBOUND = r'''def f(n: int | None = None, m: int | None = 3) -> int:
    if n is None:
        n = 10
    if m is not None:
        m = m + 1
    else:
        m = 0
    return n + m


def g(n: int | None) -> int:
    k = 0
    while n is not None:
        k += n
        n = n - 1 if n > 0 else None
    return k


def main() -> None:
    print(f(), f(1), f(None, None), f(m=5), g(4), g(None))


if __name__ == "__main__":
    main()
'''

EDGES = r'''def oi(n: int) -> int | None:
    return n


def of(x: float) -> float | None:
    return x


def ob(b: bool) -> bool | None:
    return b


def small(k: int) -> int | None:
    if k > 3:
        return None
    return k - 2


def keep(v: float | None) -> float:
    w = v
    v = None
    if w is None:
        return -1.0
    return w


def main() -> None:
    for e in range(60, 66):
        for d in range(-2, 3):
            v = oi(2 ** e + d)
            w = oi(-(2 ** e) + d)
            print(v, w, v == w, v == 2 ** e, w == -(2 ** e))
    for k in range(6):
        s = small(k)
        print(s, s == 0, s == -1, small(k) == small(2))
    x = 1.0
    y = 1.0
    for i in range(1080):
        x = x / 2
        a = of(x)
        n = of(-x / 3)
        if a is not None and n is not None:
            if a != x or n != -x / 3:
                print("bad", i)
        if i < 1020:
            y = y * 2
            b = of(y * 1.37)
            if b != y * 1.37 or keep(b) != y * 1.37:
                print("bad", i)
        if i % 37 == 0:
            print(a, n, of(y))
    big = 1e308 * 10
    nan = big - big
    print(of(0.0), of(-0.0), of(big), of(-big), of(nan), of(nan) == nan, of(0.0) == of(-0.0), of(5e-324), keep(None))
    print(ob(True), ob(False), ob(True) == ob(False), ob(False) == False)


if __name__ == "__main__":
    main()
'''

MAIN = '\n\ndef find(n: int) -> int | None:\n    return n if n > 0 else None\n\n\ndef main() -> None:\n    x = find(1)\n    y = find(2)\n    %s\n\n\nif __name__ == "__main__":\n    main()\n'


@pytest.mark.parametrize("source", [PROGRAM, SHAPES, REBOUND, EDGES], ids=["program", "shapes", "rebound", "edges"])
def test_optional_numbers_are_cpythons(tmp_path: Path, source: str):
    _compare(tmp_path, source, [()])


def test_an_uncaught_error_keeps_its_line(tmp_path: Path):
    _compare(tmp_path, MAIN % "print(x, 1 // (find(1) == 5))\n    assert find(0), 'none'", [()])


@pytest.mark.parametrize("line, says", [
    ("print(x + 1)", "`x` is `int | None`, used as an int"),
    ("print(find(3) + 1)", "bind it to a name"),
    ("print(x < y)", "used as an int"),
    ("print(x is y)", "write `==`"),
    ("print((x and y) == 3)", "name or number"),
    ("print(f'{x=}')", "aot/"),
    ("for x in range(3):\n        print(x)", "bound by a loop"),
    ("z: float | None = 1\n    print(z)", "write a float"),
    ("z: float | None = 1.0\n    print(z == x)", "of two kinds"),
    ("print(x == 1.0)", "compare it with an int"),
    ("x: float | None = y\n    print(x)", "`int | None` where `float | None` is wanted"),
])
def test_what_is_refused(tmp_path: Path, line: str, says: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, MAIN % line))
    assert says in str(raised.value), str(raised.value)


def test_lines_are_kept_and_other_programs_are_not_touched():
    text, wrong = optionals.rewrite(PROGRAM)
    assert not wrong
    before = {n.name: n.lineno for n in ast.parse(PROGRAM).body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    after = {n.name: n.lineno for n in ast.parse(text).body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    assert before == {k: v for k, v in after.items() if k in before}
    plain = "def f(s: str | None) -> int:\n    return 0 if s is None else len(s)\n"
    assert optionals.rewrite(plain) == (plain, [])


def test_a_number_that_fits_is_not_allocated(tmp_path: Path):
    """#713: the constructor allocates only behind the test that the number does not fit in the word."""
    c = aot.generate(_write(tmp_path, MAIN % "print(x)"))
    new = c.index("static inline int tpa_cls__tpo_int_new(int64_t v, tpa_cls__tpo_int **out)\n")
    body = c[new:c.index("}\n}", new) if "}\n}" in c[new:new + 400] else new + 400]
    assert "if (TPA_HELD_I64_FITS(v)) { *out = " in body and "calloc" not in body.split("\n}")[0]
