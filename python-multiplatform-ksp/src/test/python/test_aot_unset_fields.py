"""#701: an AOT program never reads a field `__init__` did not assign (typedpython/aot/fields.py). It read 0, or crashed."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot

MAIN = '\n\nif __name__ == "__main__":\n    main()\n'
# lines: 1 `class C:`, 2 `x: int`, 3 `s: str`, 5 `def __init__`, 6 the first line of its body
HEAD = "class C:\n    x: int\n    s: str\n\n    def __init__(self, n: int) -> None:\n"
USE = "\n\ndef main() -> None:\n    c = C(0)\n    print(c.x, c.s)\n" + MAIN


def _found(tmp_path: Path, source: str) -> list[tuple[int, str, str]]:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return [(f.line, f.name, f.message) for f in raised.value.findings if f.rule == "aot/unset-field"]


@pytest.mark.parametrize("body, line, field, what", [
    ("        if n:\n            self.x = n\n            self.s = 'a'\n", 5, "C.x", "can reach its end"),
    ("        self.x = n\n", 5, "C.s", "can reach its end"),
    ("        self.x = n\n        if n > 1:\n            return\n        self.s = 'a'\n", 8, "C.s", "can return here"),
    ("        self.s = 'a'\n        for i in range(n):\n            self.x = i\n", 5, "C.x", "can reach its end"),
    ("        self.s = 'a'\n        while n > 0:\n            self.x = n\n            n -= 1\n", 5, "C.x", "can reach its end"),
    ("        self.s = 'a'\n        while True:\n            if n > 3:\n                break\n            self.x = n\n"
     "            n += 1\n", 5, "C.x", "can reach its end"),
    ("        self.s = 'a'\n        try:\n            self.x = int(self.s)\n        except ValueError:\n            pass\n",
     5, "C.x", "can reach its end"),
    # read, or `self` let out, before it is assigned
    ("        self.x = n + len(self.s)\n        self.s = 'a'\n", 6, "C.s", "`self.s` is read"),
    ("        self.x += n\n        self.s = 'a'\n", 6, "C.x", "`self.x` is read"),
    ("        self.x = n\n        show(self)\n        self.s = 'a'\n\n\ndef show(c: C) -> None:\n    print(c.s)\n",
     7, "C.s", "`self` is used as a value"),
    # a helper method: what it assigns only on some path, what it reads (at its own line), a recursive one
    ("        self.s = 'a'\n        self.setup(n)\n\n    def setup(self, n: int) -> None:\n        if n:\n"
     "            self.x = n\n", 5, "C.x", "can reach its end"),
    ("        self.s = 'a'\n        self.show()\n        self.x = n\n\n    def show(self) -> None:\n        print(self.x)\n",
     11, "C.x", "`self.x` is read"),
    ("        self.s = 'a'\n        self.down(n)\n\n    def down(self, n: int) -> None:\n        if n > 0:\n"
     "            self.down(n - 1)\n            return\n        if n < 0:\n            self.x = 1\n", 5, "C.x", "reach its end"),
    ("        self.s = 'a'\n        ok = n > 0 and self.setup(n)\n\n    def setup(self, n: int) -> bool:\n"
     "        self.x = n\n        return True\n", 5, "C.x", "can reach its end"),
])
def test_a_field_that_may_be_unassigned_is_refused(tmp_path: Path, body: str, line: int, field: str, what: str):
    found = _found(tmp_path, HEAD + body + USE)
    assert (line, field) in [f[:2] for f in found], found
    message = next(m for ln, name, m in found if (ln, name) == (line, field))
    name = field[2:]
    assert what in message and f"the field `{name}` of `C` (declared at line {2 if name == 'x' else 3})" in message


def test_a_field_assigned_only_after_construction_is_refused(tmp_path: Path):
    """CPython runs this one; the rule asks `__init__` for every field, since a read cannot be checked at no cost."""
    source = HEAD + "        self.x = n\n\n\ndef main() -> None:\n    c = C(1)\n    c.s = 'late'\n    print(c.x, c.s)\n" + MAIN
    found = _found(tmp_path, source)
    assert [f[:2] for f in found] == [(5, "C.s")]
    assert "Fix: assign it on every path of `__init__`" in found[0][2] and "`self.s = ...`" in found[0][2]


def test_an_inherited_field_of_an_exception_class_is_a_field_of_the_subclass(tmp_path: Path):
    source = ("class A(Exception):\n    code: int\n\n    def __init__(self, n: int) -> None:\n        super().__init__('m')\n"
              "        if n:\n            self.code = n\n\n\nclass B(A):\n    pass\n\n\ndef main() -> None:\n    try:\n"
              "        raise B(0)\n    except B as e:\n        print(e.code)\n" + MAIN)
    assert {name for _, name, _ in _found(tmp_path, source)} == {"A.code", "B.code"}


def test_a_subclass_and_a_value_in_the_class_body(tmp_path: Path):
    """A subclass whose base assigns every field compiles (single inheritance, #443), and one that leaves a field of the base
    unassigned is refused by this rule as any class is. A field with a value in the class body is not refused by this rule (the
    AOT mode does not compile one that `__init__` may leave alone yet; it says so with another reason)."""
    source = ("class A:\n    x: int\n\n    def __init__(self) -> None:\n        self.x = 1\n\n\nclass B(A):\n    pass\n\n\n"
              "def main() -> None:\n    print(B().x)\n" + MAIN)
    _compare(tmp_path, source, [[]])
    left = source.replace("class B(A):\n    pass\n", "class B(A):\n    def __init__(self) -> None:\n        print('b')\n")
    assert [name for _, name, _ in _found(tmp_path, left)] == ["B.x"]
    source = ("class A:\n    x: int = 7\n\n    def __init__(self, n: int) -> None:\n        if n:\n            self.x = n\n\n\n"
              "def main() -> None:\n    print(A(0).x)\n" + MAIN)
    assert _found(tmp_path, source) == []


ACCEPTED = """
import sys


class Raises:                       # a path that raises makes no object
    x: int
    s: str

    def __init__(self, n: int) -> None:
        if n < 0:
            raise ValueError("negative")
        elif n == 0:
            self.x = 10
        else:
            self.x = n
        self.s = "r"


class Early:                        # every path that returns
    x: int

    def __init__(self, n: int) -> None:
        if n > 1:
            self.x = 1
            return
        self.x = 2


class Helper:                       # a method assigns, on each of its paths, and may read what is assigned
    x: int
    y: int
    s: str

    def __init__(self, n: int) -> None:
        self.s = "h"
        self.setup(n)
        self.y = self.x + 1

    def setup(self, n: int) -> None:
        if n > 0:
            self.x = n + len(self.s)
            return
        self.x = 0


class Tried:
    x: int
    y: int

    def __init__(self, s: str) -> None:
        try:
            self.x = int(s)
        except ValueError:
            self.x = -1
        finally:
            self.y = 5


class Loop:                         # a loop that is left only by `break`
    x: int

    def __init__(self, n: int) -> None:
        while True:
            self.x = n
            if n > 3:
                break
            n += 1


class Ring:                         # `self` stored in its own last field
    n: int
    next: "Ring | None"

    def __init__(self, n: int) -> None:
        self.n = n
        self.next = self


class Unread:                       # nothing in the program reads a field `spare`
    x: int
    spare: int

    def __init__(self, n: int) -> None:
        self.x = n
        if n > 100:
            self.spare = n


def main() -> None:
    for n in range(-1, 3):
        try:
            r = Raises(n)
            print(r.x, r.s)
        except ValueError as e:
            print(e)
        print(Early(n).x, Loop(n).x, Unread(n).x)
        h = Helper(n)
        print(h.x, h.y, h.s)
    for i in range(1, len(sys.argv)):
        t = Tried(sys.argv[i])
        print(t.x, t.y)
    k = Ring(4)
    m = k.next
    if m is not None:
        print(m.n)


if __name__ == "__main__":
    main()
"""


@pytest.mark.collector
def test_what_assigns_every_field_runs_as_in_cpython(tmp_path: Path):
    _compare(tmp_path, ACCEPTED, [["12", "x"]])
