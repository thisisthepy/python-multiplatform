"""TypedPython AOT (#443): default parameter values and keyword arguments of the program's own functions.

Before this change a `def` with a default was `aot/parameters` and every keyword argument `aot/keyword`. Design:
docs/design/typedpython-aot.md 4.3.2, "Defaults and keyword arguments"; the pass is typedpython/aotargs.py.

Covers:
  - functions, constructors, `self.m(...)`, methods on a name, on a list item and on a constructor call, recursion,
    a method named like a dict method (`get`) beside a real `dict.get`;
  - CPython's order: keyword values are evaluated as written (the order of the prints);
  - an ordinary small program (an inventory of items) that uses both;
  - a thread target and a `key=` function that rely on a default;
  - the refusals, one finding each: a default that is not a constant, keywords out of parameter order when both
    values run code, an unknown keyword, an argument given twice, a missing argument.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from typedpython import aot
from typedpython.aot import cc as cc_mod

def _write(tmp_path: Path, src: str, name: str = "prog.py") -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(src).lstrip(), encoding="utf-8")
    return p


def _run_aot(exe: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if cc_mod.sanitizing() and sys.platform.startswith("linux"):
        env["ASAN_OPTIONS"] = env.get("ASAN_OPTIONS", "") + ":detect_leaks=1"
    return subprocess.run([str(exe), *args], capture_output=True, text=True, env=env)


def _same(tmp_path: Path, src: str, args: list[str] | None = None) -> str:
    """The program built without CPython prints what CPython prints; returns that text."""
    p = _write(tmp_path, src)
    exe = aot.build(p, tmp_path / "prog_bin")
    cp = subprocess.run([sys.executable, str(p), *(args or [])], capture_output=True, text=True)
    r = _run_aot(exe, args or [])
    assert cp.returncode == 0, cp.stderr
    assert (r.returncode, r.stdout, r.stderr) == (0, cp.stdout, ""), r.stderr
    return r.stdout


def _messages(tmp_path: Path, source: str) -> str:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return "\n".join(f"{f.rule}: {f.message}" for f in raised.value.findings)


FORMS = """
    class Point:
        __slots__ = ("x", "y", "tag")
        x: int
        y: int
        tag: str

        def __init__(self, x: int = 0, y: int = -1, tag: str = "p") -> None:
            self.x = x
            self.y = y
            self.tag = tag

        def move(self, dx: int = 1, dy: int = 0) -> int:
            self.x += dx
            self.y += dy
            return self.x * 10 + self.y

        def twice(self, dx: int = 2) -> int:
            return self.move(dx) + self.move(dy=dx) + self.move()

        def get(self, key: str, default: int = 7) -> int:
            return self.x if key == "x" else default


    def val(n: int) -> int:
        print("val", n)
        return n


    def scale(v: float, by: float = 2.0, shift: float = 0.5, label: str = "s", loud: bool = False) -> float:
        if loud:
            print(label, v, by, shift)
        return v * by + shift


    def pick(name: str | None = None, n: int = 3) -> str:
        if name is None:
            return "none" * n
        return name * n


    def fact(n: int, acc: int = 1) -> int:
        return acc if n <= 1 else fact(n - 1, acc=acc * n)


    def main() -> None:
        p = Point()
        q = Point(5, tag="q")
        r = Point(y=val(1), x=2)
        s = Point(x=val(3), y=val(4))
        print(p.x, p.y, p.tag, q.x, q.y, q.tag, r.x, r.y, s.x, s.y)
        print(p.move(), p.move(3), p.move(dy=2), p.move(dx=val(5), dy=val(6)), p.twice(), p.twice(dx=1))
        print(scale(1.0), scale(1.0, 3.0), scale(1.0, shift=1.5), scale(2.0, loud=True, label="L"), scale(v=4.0, by=0.5))
        print(pick(), pick("ab"), pick(n=1), pick("x", n=2), fact(5), fact(n=6))
        d: dict[str, int] = {"a": 1}
        print(d.get("zz", 9), p.get("x"), p.get("k"), p.get("k", 1), p.get(key="x"), p.get("q", default=val(8)))
        ps: list[Point] = [p, q]
        print(ps[1].move(dy=val(9)), ps[0].get("k"), Point(tag="t").move(dx=4))


    if __name__ == "__main__":
        main()
"""

INVENTORY = """
    import sys


    class Item:
        __slots__ = ("name", "price", "qty", "tags")
        name: str
        price: float
        qty: int
        tags: list[str]

        def __init__(self, name: str, price: float, qty: int) -> None:
            self.name = name
            self.price = price
            self.qty = qty
            self.tags = []

        def total(self) -> float:
            return self.price * self.qty

        def label(self) -> str:
            return f"{self.name} x{self.qty} @ {self.price:.2f}"


    class Inventory:
        __slots__ = ("items", "by_name", "log")
        items: list[Item]
        by_name: dict[str, Item]
        log: list[str]

        def __init__(self) -> None:
            self.items = []
            self.by_name = {}
            self.log = []

        def add(self, name: str, price: float, qty: int = 1) -> Item:
            if name in self.by_name:
                self.by_name[name].qty += qty
                self.log.append("more " + name)
                return self.by_name[name]
            item = Item(name, price, qty)
            self.items.append(item)
            self.by_name[name] = item
            self.log.append(f"new {name}")
            return item

        def value(self) -> float:
            return sum((i.total() for i in self.items), 0.0)

        def cheapest(self) -> Item:
            best: Item = self.items[0]
            for i in self.items:
                if i.price < best.price:
                    best = i
            return best

        def names(self) -> list[str]:
            return sorted(i.name for i in self.items)


    def main() -> None:
        inv = Inventory()
        inv.add("apple", 0.5, 10)
        inv.add("pear", 0.75)
        inv.add("apple", 0.5, 5).tags.append("fruit")
        inv.add("nut", 2.25, qty=3)
        print(inv.value(), inv.cheapest().name, inv.names())
        for item in inv.items:
            print(item.label(), item.tags, len(item.tags))
        counts = {i.name: i.qty for i in inv.items}
        print(counts, max(counts.values()), [n.upper() for n in inv.names() if "a" in n])
        best = inv.cheapest()
        print(best.name, best.total(), inv.log[-1], len(inv.log))
        total_qty = 0
        for name, it in inv.by_name.items():
            total_qty += it.qty
        print(total_qty, inv.by_name["nut"].label(), inv.items[0].tags[0] if inv.items[0].tags else "-")


    if __name__ == "__main__":
        main()
"""

THREAD = """
    import threading


    def work(out: list[int], n: int = 5, k: int = 2) -> None:
        out.append(n * k)


    def main() -> None:
        out: list[int] = []
        t = threading.Thread(target=work, args=(out, 3))
        t.start()
        t.join()
        print(out)


    if __name__ == "__main__":
        main()
"""

KEY = """
    def weight(s: str, bias: int = 1) -> int:
        return len(s) + bias


    def main() -> None:
        xs: list[str] = ["ccc", "a", "bb"]
        ys: list[str] = sorted(xs, key=weight)
        print(ys, weight("ab"), weight("ab", 5))


    if __name__ == "__main__":
        main()
"""

REFUSED = """
    class P:
        __slots__ = ("x",)
        x: int

        def __init__(self, x: int = 0) -> None:
            self.x = x

        def move(self, dx: int = 1, dy: int = 0) -> int:
            return self.x + dx * 10 + dy


    def val(n: int) -> int:
        print("val", n)
        return n


    DEF


    def main() -> None:
        p = P()
        print(CALL)


    if __name__ == "__main__":
        main()
"""

F = "def f(a: int, b: int = 2, c: int = 3) -> int:\n        return a * 100 + b * 10 + c"


def _refused(tmp_path: Path, definition: str, call: str) -> list[str]:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, REFUSED.replace("    DEF", "    " + definition).replace("CALL", call)))
    return [f"{f.rule}: {f.message}" for f in raised.value.findings if "the call of main" not in f.message]


def test_every_form_prints_what_cpython_prints(tmp_path: Path):
    out = _same(tmp_path, FORMS).splitlines()
    assert out[:3] == ["val 1", "val 3", "val 4"]               # `Point(y=val(1), x=2)`, then `Point(x=val(3), y=val(4))`
    assert out[3] == "0 -1 p 5 -1 q 2 1 3 4"
    assert out[-3:] == ["9 17 7 1 17 8", "val 9", "68 7 39"]    # a real dict.get beside `Point.get`; chains


def test_an_ordinary_program_with_defaults_and_keywords(tmp_path: Path):
    out = _same(tmp_path, INVENTORY).splitlines()
    assert out[0] == "15.0 apple ['apple', 'nut', 'pear']"


def test_a_thread_target_takes_its_defaults(tmp_path: Path):
    assert _same(tmp_path, THREAD) == "[6]\n"


def test_a_key_function_takes_its_default(tmp_path: Path):
    assert _same(tmp_path, KEY) == "['a', 'bb', 'ccc'] 3 7\n"


def test_keywords_in_parameter_order_and_a_constant_moved(tmp_path: Path):
    for call, text in (("f(1, b=val(4), c=val(5))", "val 4\nval 5\n145\n"), ("f(1, c=9, b=val(4))", "val 4\n149\n"),
                       ("f(a=7)", "723\n")):
        src = REFUSED.replace("    DEF", "    " + F).replace("CALL", call)
        assert _same(tmp_path, src) == text


@pytest.mark.parametrize("definition, call, rule, words", [
    (F, "f(1, c=val(5), b=val(4))", "aot/keyword", "not written in the order of its parameters"),
    (F, "p.move(dy=val(1), dx=val(2))", "aot/keyword", "write `dx=..., dy=...`"),
    (F, "f(1, d=4)", "aot/keyword", "`f` has no parameter `d`"),
    (F, "p.move(dz=1)", "aot/keyword", "`P.move` has no parameter `dz`"),
    (F, "P(y=1).x", "aot/keyword", "`P` has no parameter `y`"),
    (F, "f(1, a=4)", "aot/keyword", "`f` is given `a` twice"),
    (F, "f(b=4)", "aot/keyword", "gives no `a`, which has no default"),
    (F, "f()", "aot/parameters", "gives no `a`, which has no default"),
])
def test_a_call_cpython_would_refuse_or_reorder_is_one_finding(tmp_path: Path, definition: str, call: str, rule: str,
                                                              words: str):
    found = _refused(tmp_path, definition, call)
    assert len(found) == 1 and found[0].startswith(rule + ": ") and words in found[0], found


@pytest.mark.parametrize("default", ["[]", "{}", "val(1)", "(1, 2)"])
def test_a_default_that_is_not_a_constant_is_refused(tmp_path: Path, default: str):
    found = _refused(tmp_path, f"def f(a: int, b: object = {default}) -> int:\n        return a", "f(1)")
    assert any(m.startswith("aot/parameters: ") and "a default parameter value is a constant" in m
               and "shares that one object" in m for m in found), found


def test_a_keyword_only_parameter_is_still_refused(tmp_path: Path):
    found = _refused(tmp_path, "def f(a: int, *, b: int = 2) -> int:\n        return a + b", "f(1, b=3)")
    assert any("only plain positional parameters are supported" in m for m in found), found
