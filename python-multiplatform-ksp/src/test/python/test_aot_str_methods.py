"""#443: `__str__`, `__repr__` and `__eq__` of the program's classes in the AOT mode."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot, dunders

PROGRAM = r'''class P:
    x: int
    name: str

    def __init__(self, x: int, name: str) -> None:
        self.x = x
        self.name = name

    def __repr__(self) -> str:
        return f"P({self.x}, {self.name!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, P):
            return NotImplemented
        return self.x == other.x and self.name == other.name


class Both:
    n: int
    p: P

    def __init__(self, n: int) -> None:
        self.n = n
        self.p = P(n, "in")

    def __str__(self) -> str:
        print("str", end=";")
        self.n += 1
        if self.n > 6:
            raise ValueError("too big")
        return f"<{self.n} {self.p}>"

    def __repr__(self) -> str:
        return f"Both({self.p!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Both) and self.n == other.n


class Plain:
    v: int

    def __init__(self, v: int) -> None:
        self.v = v


def make(n: int) -> P:
    print("make", n)
    return P(n, "it's")


def bump(b: Both) -> int:
    b.n += 1
    return b.n


def main() -> None:
    p = P(1, "a")
    print(p)
    print(str(p), repr(p), f"{p} {p!r} {p!s}")
    print(make(2))
    ps = [P(3, "b"), P(4, "c")]
    print(ps[0], ps[1].name, make(5), sep="|", end="!\n")
    print(ps)
    print(f"{ps}", str(ps))
    none: list[P] = []
    print(none, p)
    b = Both(1)
    print(b, bump(b), b, b.n)
    print(b == Both(4), b != Both(4), b.p == P(1, "in"), make(1) == make(1), p == p)
    d = {"k": p}
    print(d["k"], "x", d["k"] == p)
    q = Plain(1)
    r = Plain(1)
    if q == r or q != q:
        print("no")
    print(q == q, q == r, q != r)
    print(p in ps, P(4, "c") in ps, ps.index(P(4, "c")))
    print(", ".join([str(z) for z in ps]))
    try:
        print("a", b, "b", b, "c", b)
    except ValueError as e:
        print("!", e)


if __name__ == "__main__":
    main()
'''

P = '''class P:
    x: int

    def __init__(self, x: int) -> None:
        self.x = x

'''
REPR = "    def __repr__(self) -> str:\n        return f'P({self.x})'\n\n"
STR = "    def __str__(self) -> str:\n        return f'<{self.x}>'\n\n"
MAIN = '\n\ndef main() -> None:\n    p = P(1)\n    ps = [P(2)]\n    %s\n\n\nif __name__ == "__main__":\n    main()\n'


def test_print_str_repr_and_eq_are_cpythons(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [()])


def test_an_uncaught_error_of_str_comes_after_what_was_written(tmp_path: Path):
    bad = "    def __str__(self) -> str:\n        raise ValueError(f'no text {self.x}')\n\n"
    _compare(tmp_path, P + bad + MAIN % "print('before', 2, p, 'after')", [()])


@pytest.mark.parametrize("line", ["print(p)", "print(str(p))", "print(f'{p}')", "print(repr(p))", "print(ps)", "print(1, p)"])
def test_an_instance_with_no_text_is_refused(tmp_path: Path, line: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, P + MAIN % line))
    assert "(aot/repr)" in str(raised.value) and "def __repr__(self) -> str:" in str(raised.value)


def test_repr_does_not_use_str(tmp_path: Path):
    aot.generate(_write(tmp_path, P + STR + MAIN % "print(p, str(p), f'{p}')"))
    for line in ("print(repr(p))", "print(f'{p!r}')", "print(ps)"):
        with pytest.raises(aot.AotError, match="aot/repr"):
            aot.generate(_write(tmp_path, P + STR + MAIN % line))


def test_a_list_that_could_hold_itself_is_refused(tmp_path: Path):
    source = P.replace("    x: int\n", "    x: int\n    kids: list[P]\n", 1).replace(
        "self.x = x\n", "self.x = x\n        self.kids = []\n") + REPR
    with pytest.raises(aot.AotError, match="could hold itself"):
        aot.generate(_write(tmp_path, source + MAIN % "print(ps)"))


@pytest.mark.parametrize("body, now", [
    ("if not isinstance(other, C):\n   return NotImplemented\n  return self.x == other.x", "return self.x == other.x"),
    ("if isinstance(other, C):\n   return self.x == other.x\n  return NotImplemented", "return self.x == other.x"),
    ("if isinstance(other, C):\n   return self.x == other.x\n  else:\n   return False", "return self.x == other.x"),
    ("return isinstance(other, C) and self.x == other.x", "return self.x == other.x"),
    ("return not isinstance(other, C) or self.x == other.x", "return self.x == other.x"),
    ("return self.x == other.x if isinstance(other, C) else NotImplemented", "return self.x == other.x"),
])
def test_an_eq_of_object_is_folded(body: str, now: str):
    tree = ast.parse(f"class C:\n def __eq__(self, other: object) -> bool:\n  {body}\n")
    dunders.normalise(tree)
    assert ast.unparse(tree).split("\n") == ["class C:", "", "    def __eq__(self, other: C) -> bool:", "        " + now]


@pytest.mark.parametrize("body", [
    "if self.x > 3:\n   return NotImplemented\n  return self.x == other.x",
    "other = self\n  return True",
])
def test_an_eq_that_cannot_be_folded_is_left(body: str):
    tree = ast.parse(f"class C:\n def __eq__(self, other: object) -> bool:\n  {body}\n")
    before = ast.dump(tree)
    dunders.normalise(tree)
    assert ast.dump(tree) == before
