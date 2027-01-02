"""#443: inheritance in the AOT mode (typedpython/aot/inherit.py): programs print what CPython prints, and what is refused has
a reason."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _need_cc
from typedpython import aot, aotcheck
from typedpython.aot import inherit

PROGRAMS = {
    "shapes": r'''
from abc import ABC, abstractmethod


class Shape(ABC):
    name: str

    def __init__(self, name: str) -> None:
        self.name = name

    @abstractmethod
    def area(self) -> float: ...

    def scaled(self, k: float = 2.0) -> float:
        return self.area() * k

    def __str__(self) -> str:
        return f"{self.name}({self.area():.2f})"


class Circle(Shape):
    r: float

    def __init__(self, r: float) -> None:
        super().__init__("circle")
        self.r = r

    def area(self) -> float:
        return 3.0 * self.r * self.r


class Rect(Shape):
    w: float
    h: float

    def __init__(self, w: float, h: float, name: str = "rect") -> None:
        Shape.__init__(self, name)
        self.w = w
        self.h = h

    def area(self) -> float:
        return self.w * self.h

    def scaled(self, k: float = 2.0) -> float:
        return super().scaled(k) + 0.5


class Square(Rect):
    def __init__(self, s: float) -> None:
        super().__init__(s, s, "square")

    def __str__(self) -> str:
        return "sq:" + super().__str__()


def biggest(xs: list[Shape]) -> Shape | None:
    best: Shape | None = None
    for x in xs:
        if best is None or x.area() > best.area():
            best = x
    return best


def width(s: Shape | None) -> float:
    if isinstance(s, Rect):
        return s.w
    if isinstance(s, (Circle, Square)):
        return -1.0
    return 0.0


def main() -> None:
    xs: list[Shape] = [Circle(1.0), Rect(2.0, 3.0), Square(1.5), Rect(h=1.0, w=4.0)]
    for x in xs:
        print(x, x.scaled(), x.scaled(3.0), width(x), isinstance(x, Shape), isinstance(x, Square))
    b = biggest(xs)
    if b is not None:
        print("biggest", b)
    print(width(None), biggest([]) is None)
    c = Circle(2.0)
    c.r += 1.0
    print(c.r, c.area(), str(c))
    d: dict[str, Shape] = {"a": c, "b": Square(2.0)}
    for k in d:
        print(k, d[k].area())


if __name__ == "__main__":
    main()
''',
    "tree": r'''


class Node:
    pos: int

    def __init__(self, pos: int) -> None:
        self.pos = pos

    def value(self, env: dict[str, int]) -> int:
        raise NotImplementedError("value")

    def children(self) -> "list[Node]":
        none: list[Node] = []
        return none


class Num(Node):
    v: int

    def __init__(self, pos: int, v: int) -> None:
        super().__init__(pos)
        self.v = v

    def value(self, env: dict[str, int]) -> int:
        return self.v


class Var(Node):
    name: str
    seen: list[str]

    def __init__(self, pos: int, name: str) -> None:
        super().__init__(pos)
        self.name = name
        self.seen = [name, "x" * pos]

    def value(self, env: dict[str, int]) -> int:
        if self.name not in env:
            raise ValueError(f"unbound {self.name} at {self.pos}")
        return env[self.name]


class Bin(Node):
    left: Node
    right: Node | None

    def __init__(self, pos: int, left: Node, right: Node | None) -> None:
        super().__init__(pos)
        self.left = left
        self.right = right

    def children(self) -> "list[Node]":
        out = [self.left]
        if self.right is not None:
            out.append(self.right)
        return out


class Add(Bin):
    def value(self, env: dict[str, int]) -> int:
        r = self.right
        return self.left.value(env) + (r.value(env) if r is not None else 0)


class Mul(Bin):
    def value(self, env: dict[str, int]) -> int:
        r = self.right
        if r is None:
            return self.left.value(env)
        return self.left.value(env) * r.value(env)


class Loop(Bin):
    def value(self, env: dict[str, int]) -> int:
        return -self.pos


def count(n: Node) -> int:
    total = 1
    for c in n.children():
        total += count(c)
    return total


def fold(n: Node) -> Node:
    if isinstance(n, Bin):
        left = fold(n.left)
        right: Node | None = n.right
        if right is not None:
            right = fold(right)
        if isinstance(left, Num) and isinstance(right, Num):
            if isinstance(n, Add):
                return Num(n.pos, left.v + right.v)
            return Num(n.pos, left.v * right.v)
        if isinstance(n, Add):
            return Add(n.pos, left, right)
        return Mul(n.pos, left, right)
    return n


def main() -> None:
    env = {"a": 3, "b": 4}
    e: Node = Add(0, Mul(1, Num(2, 5), Num(3, 6)), Mul(4, Var(5, "a"), Var(6, "b")))
    print(e.value(env), count(e))
    f = fold(e)
    print(f.value(env), count(f), f is e, f.pos)
    if isinstance(f, Bin) and not isinstance(f, Mul):
        print("bin", isinstance(f.left, Num), f.left.pos)
    total = 0
    for i in range(20000):
        t = Add(i, Num(i, i), Var(1, "a"))
        total += t.value(env)
    print(total)
    lo = Loop(1, Num(1, 1), None)
    lo.left = lo
    print(lo.pos)
    try:
        print(Var(9, "zz").value(env))
    except ValueError as x:
        print(x)
    items: list[Node] = [Num(1, 2), Var(2, "a")]
    print(isinstance(items[1], Var), isinstance(items[0], (Var, Bin)))
    print(count(Num(1, 1)))


if __name__ == "__main__":
    main()
''',
    "animals": r'''
"""Deep chain, generic containers, optional, text fields only below, module constants, comments in odd places."""
import math
import sys

LIMIT = 3


# a comment before
class Animal:  # trailing
    """An animal."""

    name: str
    legs: int  # legs

    def __init__(self, name: str, legs: int = 4) -> None:
        self.name = name
        self.legs = legs

    # between methods
    def sound(self) -> str:
        return "..."

    def speak(self, times: int = 3, sep: str = " ") -> str:
        out = self.sound()
        for _ in range(times - 1):
            out += sep + self.sound()
        return out

    def rename(self, name: str) -> None:
        self.name = name

    def older(self) -> "Animal":
        return self

    def __repr__(self) -> str:
        return f"<{self.name}>"


class Dog(Animal):
    tricks: list[str]
    best: "Animal | None"

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.tricks = []
        self.best = None

    def sound(self) -> str:
        return "woof"

    def rename(self, name: str) -> None:
        self.tricks.append(self.name)
        super().rename(
            name.upper()
        )

    def __str__(self) -> str:
        return """dog
  named """ + self.name


class Puppy(Dog):
    def sound(self) -> str:
        if self.legs > 3:
            return super().sound() + "!"
        return Animal.sound(self)

    def older(self) -> Animal:
        d = Dog(self.name)
        d.best = self
        return d


class Snake(Animal):
    length: float

    def __init__(self, name: str, length: float) -> None:
        Animal.__init__(self, name, legs=0)
        self.length = length

    def sound(self) -> str:
        return f"s{self.length:.1f}"


class Cat(Animal):
    pass


def describe(a: Animal | None) -> str:
    if a is None:
        return "nobody"
    if isinstance(a, Dog):
        b = a.best
        return "dog " + str(len(a.tricks)) + (" of " + b.name if b is not None else "")
    elif isinstance(a, Snake):
        return "snake " + str(math.floor(a.length))
    return "other"


def pick(k: int) -> Animal:
    if k % 4 == 0:
        return Dog("d")
    if k % 4 == 1:
        return Puppy("p")
    if k % 4 == 2:
        return Snake("s", 1.5)
    return Cat("c", 5)


def main() -> None:
    farm: dict[int, Animal] = {}
    for k in range(6):
        farm[k] = pick(k)
    for k, a in farm.items():
        a.rename(a.name + str(k))
        print(k, repr(a), a.speak(), a.speak(2, sep="-"), a.speak(times=1), a.legs)
        print(str(a), describe(a))
        o = a.older()
        print(o is a, describe(o), o.name)
    print(describe(None), len(sys.argv))
    stable: list[Animal] = [a for a in farm.values() if isinstance(a, Dog)]
    print(len(stable), stable[0].name)
    animals: list[Animal] = [pick(k) for k in range(5)]
    byname = sorted(animals, key=lambda a: a.name)
    print([a.name for a in byname])
    print([a.sound() for a in animals if not isinstance(a, (Snake, Cat))])
    p = Puppy("x")
    p.legs = 3
    print(p.speak(), p.tricks)
    pair: tuple[Animal, int] = (p, 1)
    print(pair[0].name, pair[1])


if __name__ == "__main__":
    main()
''',
    "with": r'''
class Res:
    n: int
    def __init__(self, n: int) -> None:
        self.n = n
    def __enter__(self) -> "Res":
        print("in", self.n)
        return self
    def __exit__(self, a, b, c) -> None:
        self.close()
    def close(self) -> None:
        print("close", self.n)
class File(Res):
    def close(self) -> None:
        print("file", self.n)
def main() -> None:
    with File(3) as f:
        print(f.n)
if __name__ == "__main__":
    main()
''',
    "exceptions": r'''
class E1(Exception):
    code: int
    def __init__(self, code: int) -> None:
        super().__init__(f"e{code}")
        self.code = code
class E2(E1):
    pass
class A:
    k: int
    def __init__(self, k: int) -> None:
        if k < 0:
            raise E2(k)
        self.k = k
    def f(self) -> int:
        raise E1(self.k)
class B(A):
    def f(self) -> int:
        return self.k
def main() -> None:
    for i in range(3):
        try:
            a: A = B(i - 1)
            if i == 2:
                a = A(7)
            print(a.f())
        except E2 as e:
            print("e2", e, e.code)
        except E1 as e:
            print("e1", e)
if __name__ == "__main__":
    main()
''',
    "threads": r'''
import threading


class Task:
    n: int
    out: int

    def __init__(self, n: int) -> None:
        self.n = n
        self.out = 0

    def step(self) -> int:
        return self.n


class Twice(Task):
    def step(self) -> int:
        return self.n * 2


def work(t: Task) -> None:
    for _ in range(1000):
        t.out += t.step()


def main() -> None:
    a: Task = Task(1)
    b: Task = Twice(1)
    x = threading.Thread(target=work, args=(a,))
    y = threading.Thread(target=work, args=(b,))
    x.start()
    y.start()
    x.join()
    y.join()
    print(a.out, b.out)


if __name__ == "__main__":
    main()
''',
    "isinstance": r'''
class A:
    k: int
    n: "A | None"
    def __init__(self, k: int) -> None:
        self.k = k
        self.n = None
    def f(self, x: int) -> int:
        return x
class B(A):
    s: str
    def __init__(self, k: int) -> None:
        super().__init__(k)
        self.s = "b" * k
    def f(self, x: int) -> int:
        return x + self.k
    def only(self) -> str:
        return self.s
class C(B):
    pass
def mk(k: int) -> A:
    return B(k)
def main() -> None:
    a: A = B(2)
    if isinstance(a, B):
        a.n = a
        print(a.only(), a.f(3))
    d: dict[str, A] = {}
    d["x"] = C(3)
    x = d["x"]
    if isinstance(x, B):
        print(x.s, isinstance(x, C))
    print(isinstance(d["x"], C), isinstance(mk(1), (C, B)), isinstance(x, B) == True, not isinstance(x, C))
    xs: list[A] = [B(1), C(2)]
    print(sum([x.f(1) for x in xs]), any([isinstance(x, C) for x in xs]), isinstance(xs[1], (A, C)))
    print(isinstance(a.n, B), isinstance(a.n, C))
    e = A(1)
    print(isinstance(e.n, B), e.n is None)
    for i in range(20000):
        b = C(3)
        e.n = b
        b.n = A(1)
        b.n = b
    m = e.n
    if isinstance(m, C):
        print(m.s)
if __name__ == "__main__":
    main()
''',
}

BASE = '''class Shape:
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def area(self) -> int:
        return self.n


class Sq(Shape):
    def area(self) -> int:
        return super().area() * self.n
'''

MAIN = '''import base
from base import Shape


class Cube(base.Sq):
    d: int

    def __init__(self, n: int) -> None:
        super().__init__(n)
        self.d = 2

    def area(self) -> int:
        return base.Sq.area(self) * self.d


def total(xs: list[Shape]) -> int:
    t = 0
    for x in xs:
        t += x.area()
        if isinstance(x, Cube):
            t += x.d
        elif isinstance(x, base.Sq):
            t += 100
    return t


if __name__ == "__main__":
    print(total([Shape(3), base.Sq(4), Cube(5)]))
'''

REFUSED = """
class A:
    k: int

    def __init__(self) -> None:
        self.k = 1

    def f(self, x: int) -> int:
        return x


class B(A):
    r: float

    def __init__(self) -> None:
        super().__init__()
        self.r = 1.0

    #class


class H:
    s: A

    def __init__(self) -> None:
        self.s = B()

    def mut(self) -> None:
        self.s = A()


def main() -> None:
    h = H()
    a: A = A()
    #main


if __name__ == "__main__":
    main()
"""


def _library(files_dir: Path, exports: list[str]) -> list[str]:
    """The rules a library build of `lib.py` is refused with."""
    try:
        aot.library.build_library(files_dir / "lib.py", files_dir / "out", exports=exports, prefix="q")
    except aot.AotError as e:
        return [f.rule for f in e.findings]
    return []


@pytest.mark.collector
@pytest.mark.parametrize("name", PROGRAMS)
def test_a_program_prints_what_cpython_prints(tmp_path: Path, name: str):
    _compare(tmp_path, PROGRAMS[name].lstrip("\n"), [[]])


def test_a_hierarchy_over_two_modules(tmp_path: Path):
    (tmp_path / "base.py").write_text(BASE, encoding="utf-8")
    _compare(tmp_path, MAIN, [[]])


@pytest.mark.parametrize("place,text,rule,says", [
    # a class the object is not: never compiled, whatever hides it from the type checker
    ("main", "print(a.r)", "aot/type-check", "has no attribute `r`"),
    ("main", "print(a.r)  # type: ignore", "aot/type-check", "has no attribute `r`"),
    ("main", "print(a.r)  # pyrefly: ignore", "aot/type-check", "has no attribute `r`"),
    ("main", "if isinstance(h.s, B):\n        h.mut()\n        print(h.s.r)", "aot/type-check", "bind the value to a name"),
    ("main", "h.s = B()\n    h.mut()\n    print(h.s.r)", "aot/type-check", "bind the value to a name"),
    ("main", "d = {1: a}\n    d[1] = B()\n    print(d[1].r)", "aot/type-check", "bind the value to a name"),
    # what CPython says of a class by itself
    ("main", "print(type(a) is B)", "aot/inheritance", "used as a value"),
    ("main", "print(f'{isinstance(a, B)=}')", "aot/inheritance", "shows the text"),
    ("main", "print(a)", "aot/front-end", "aot/repr"),
    ("main", "print(isinstance(a, (B, int)))", "aot/inheritance", "more than one hierarchy"),
    # the shapes that are left out
    ("class", "def f(self, x: int, y: int = 1) -> int:\n        return x", "aot/inheritance", "differs from"),
    ("class", "def __eq__(self, o: object) -> bool:\n        return True", "aot/inheritance", "depends on both objects"),
    ("class", "def __del__(self) -> None:\n        pass", "aot/del-inherit", "`__del__`"),
    ("class", "def g(self) -> None:\n        self.z = 1", "aot/inheritance", "declared in none"),
    ("class", "LIMIT = 3", "aot/inheritance", "only bare field annotations and methods"),
    ("class", "z: int", "aot/unset-field", "before the field `z` of `B`"),
])
def test_what_is_refused_says_why(tmp_path: Path, place: str, text: str, rule: str, says: str):
    source = REFUSED.replace(f"#{place}", text)
    path = tmp_path / "prog.py"
    path.write_text(source, encoding="utf-8")
    if text == "z: int":
        path.write_text(source.replace("#main", "b = B()\n    print(b.z)"), encoding="utf-8")
    with pytest.raises(aot.AotError) as e:
        aot.generate(path)
    found = [f for f in e.value.findings if f.rule == rule and says in f.message]
    assert found, [str(f) for f in e.value.findings]
    assert "_tp" not in found[0].message and "tpnew" not in found[0].message


def test_an_abstract_class_is_not_constructed(tmp_path: Path):
    path = tmp_path / "prog.py"
    path.write_text(PROGRAMS["shapes"].replace("c = Circle(2.0)", 'c = Circle(2.0)\n    print(Shape("s"))'), encoding="utf-8")
    with pytest.raises(aot.AotError) as e:
        aot.generate(path)
    assert any("abstract" in f.message for f in e.value.findings), [str(f) for f in e.value.findings]


def test_a_method_nothing_overrides_is_called_directly(tmp_path: Path):
    path = tmp_path / "prog.py"
    path.write_text(PROGRAMS["animals"].lstrip("\n"), encoding="utf-8")
    joined = inherit.join(path, None)
    assert joined is not None and not joined.findings
    assert joined.source.count("def speak(") == 1 and "_tpi6_Animal_speak" not in joined.source
    assert "_tpi6_Animal_sound" in joined.source
    assert all(1 <= n <= path.read_text().count("\n") + 1 for _, n in joined.lines)


def test_a_program_without_inheritance_is_not_touched(tmp_path: Path):
    path = tmp_path / "prog.py"
    path.write_text("class A:\n    pass\n\n\nclass E(ValueError):\n    pass\n\n\nclass F(E):\n    pass\n", encoding="utf-8")
    assert inherit.join(path, None) is None


def test_the_names_are_shown_as_written():
    assert inherit.shown("f(tpnew6_Circle(1), Shape._tpi6_Circle_area)") == "f(Circle(1), Circle.area)"


def test_the_check_reports_the_classes_as_written(tmp_path: Path):
    path = tmp_path / "prog.py"
    path.write_text(PROGRAMS["shapes"].lstrip("\n"), encoding="utf-8")
    report = aotcheck.check(path)
    assert not report.findings, report.lines()
    names = {s.name: s for s in report.functions}
    assert {"Shape", "Shape.area", "Circle.area", "Square.__str__", "width"} <= set(names)
    assert not any("_tp" in n or "tpnew" in n for n in names)
    assert all(s.ready for s in names.values()), report.lines()
    assert names["Circle.area"].line == next(i for i, x in enumerate(path.read_text().split("\n"), 1) if "return 3.0" in x) - 1


def test_a_library_uses_a_hierarchy_inside_only(tmp_path: Path):
    _need_cc()
    from typedpython.aot import library     # noqa: F401 - `aot.library`

    (tmp_path / "lib.py").write_text(BASE + """

def total(n: int) -> int:
    xs: list[Shape] = [Shape(n), Sq(n)]
    t = 0
    for x in xs:
        t += x.area()
    return t


def make(n: int) -> Shape:
    return Sq(n)
""", encoding="utf-8")
    assert _library(tmp_path, ["total"]) == []
    assert _library(tmp_path, ["make"]) == ["aot/library-type"]
