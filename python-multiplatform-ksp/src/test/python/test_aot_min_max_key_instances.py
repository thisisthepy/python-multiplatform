"""TypedPython AOT (#443): `min(xs, key=k)` and `max(xs, key=k)` of instances of a program class.

Before this change they were refused: the loop they mean started from a placeholder of the items' type, and an
instance has none. Design: docs/design/typedpython-aot.md 4.3.2, "min() and max() of instances, by a key".

Covers:
  - a key that is a function, a lambda, a float, an int and a str key; the first of equal keys is kept (`is`);
  - an annotated target, a target with no annotation, a `return`, a filtering generator and a list comprehension;
  - an empty iterable raises CPython's ValueError;
  - the refusals: a class with a `__del__` (or holding one), `default=`, and no key at all.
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


ITEMS = """
    class Item:
        name: str
        price: float
        qty: int

        def __init__(self, name: str, price: float, qty: int) -> None:
            self.name = name
            self.price = price
            self.qty = qty


    def by_price(it: Item) -> float:
        return it.price


    def pick(items: list[Item]) -> Item:
        return max(items, key=lambda it: it.price * it.qty)


    def main() -> None:
        items: list[Item] = [Item("pear", 2.5, 3), Item("apple", 1.0, 7), Item("nut", 9.0, 1), Item("fig", 1.0, 2)]
        cheap: Item = min(items, key=by_price)
        dear: Item = max(items, key=by_price)
        most: Item = max(items, key=lambda it: it.qty)
        first: Item = min(items, key=lambda it: it.name)
        last = max(items, key=lambda it: it.name)
        print(cheap.name, dear.name, most.name, first.name, last.name, pick(items).name, cheap is items[1])
        few: list[Item] = [it for it in items if it.qty < 3]
        lean = min((it for it in items if it.price > 1.0), key=by_price)
        top: Item = max(few, key=by_price)
        print(top.name, lean.name, len(few))
        try:
            nobody: Item = max([it for it in items if it.qty > 99], key=by_price)
            print(nobody.name)
        except ValueError as e:
            print("ValueError", e)
        words: list[str] = ["ccc", "a", "bb", "dd"]
        longest: str = max(words, key=len)
        late: str = max(words, key=lambda w: w[-1])
        nums: list[int] = [3, -7, 5, -2]
        far: int = max(nums, key=abs)
        near: int = min(nums, key=lambda n: n * n)
        print(longest, late, far, near)


    if __name__ == "__main__":
        main()
"""

FINAL = """
    class R:
        n: int

        def __init__(self, n: int) -> None:
            self.n = n

        def __del__(self) -> None:
            print("del", self.n)


    def main() -> None:
        rs: list[R] = [R(3), R(1), R(2)]
        low: R = min(rs, key=lambda r: r.n)
        print(low.n)
        rs.clear()
        print("cleared")
        low = R(9)
        print("rebound")


    if __name__ == "__main__":
        main()
"""


def _found(tmp_path: Path, source: str) -> list[str]:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return [f"{f.rule}: {f.message}" for f in raised.value.findings if "the call of main" not in f.message]


def test_the_best_instance_by_its_key_is_what_cpython_gives(tmp_path: Path):
    out = _same(tmp_path, ITEMS).splitlines()
    assert out == ["apple nut apple apple pear nut True", "nut pear 2", "ValueError max() iterable argument is empty",
                   "ccc dd -7 -2"]


def test_a_class_with_a_finalizer_is_refused_with_the_reason(tmp_path: Path):
    found = _found(tmp_path, FINAL)
    assert len(found) == 1 and "a `R` has a `__del__` to run" in found[0] and "write the loop" in found[0], found


def test_a_class_that_holds_one_with_a_finalizer_is_refused(tmp_path: Path):
    src = FINAL.replace("def main() -> None:", """class Box:
        r: R
        w: int

        def __init__(self, r: R, w: int) -> None:
            self.r = r
            self.w = w


    def main() -> None:
        bs: list[Box] = [Box(R(5), 2), Box(R(6), 1)]
        light: Box = min(bs, key=lambda b: b.w)
        print(light.w)""")
    found = _found(tmp_path, src)
    assert any("a `Box` has a `__del__` to run" in m for m in found), found


@pytest.mark.parametrize("call, words", [
    ("min(items, key=by_price, default=spare)", "the default= of min() has the items' type"),
    ("max(items)", "compiles max() of int, float, str or bool items"),
])
def test_what_is_not_built_says_so(tmp_path: Path, call: str, words: str):
    src = ITEMS.replace("cheap: Item = min(items, key=by_price)", "spare: Item = items[0]\n        cheap: Item = " + call)
    assert src != ITEMS
    found = _found(tmp_path, src)
    assert any(words in m for m in found), found
