"""#695 (part of #443): `for` over sorted(d.items()), sorted(set) and other reducer calls and comprehensions in the
loop's header, in the AOT mode (typedpython/comprehensions.py `hoist_inline(loops=True)`, `_tuple_key`)."""
from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot, comprehensions, frontend, ir, verify

PROGRAM = """
import sys


def show(d: dict[str, float]) -> None:
    for k, v in sorted(d.items(), reverse=True):
        print(k, v)


def first_big(d: dict[int, bool], n: int) -> int:
    for k, v in sorted(d.items()):
        if v and k > n:
            return k
    return -1


def main() -> None:
    ws = sys.argv[1].split(",")
    d: dict[str, int] = {}
    for w in ws:
        d[w] = d.get(w, 0) + 1
    for k, v in sorted(d.items()):
        print(k, v)
    for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0])):
        print(k, v)
    down = len(ws) > 2
    for k in sorted(d, key=len, reverse=down):
        print(k)
    for i, k in enumerate(sorted(d.keys())):
        if i == 1:
            continue
        for v in sorted(d.values()):
            if v > 1:
                break
            print(i, k, v)
    x = sorted(d.items())
    print(x, len(x))
    s = set(ws)
    for w in sorted(s):
        print(repr(w))
    lens = {len(w) for w in ws}
    print(sorted(lens, reverse=True))
    for n in sorted(lens):
        print(n)
    pairs = [(w, i % 2) for i, w in enumerate(ws)]
    for w, i in sorted(pairs):
        print(w, i)
    for w in [w for w in ws if w != "a"]:
        print(w)
    for w in sorted(d):                 # the list is made before the loop: the dict may change in it
        d[w + "!"] = 0
        d.pop(w)
    for k, v in sorted(d.items()):
        print(k, v)
    show({"nan": float("nan"), "b": 0.5, "a": -0.0})
    print(first_big({5: False, 9: True, 2: True, 7: True}, 4), first_big({}, 0))


if __name__ == "__main__":
    main()
"""


def test_loops_over_sorted_print_what_cpython_prints(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["b,a,b,ccc,a,b"], ["a"], [""], ["\u00e9,z,\U0001f600,\uffff,Z,z"]])


@pytest.mark.parametrize("body, needle", [
    # the order of a set is still not seen: a plain loop, a key that can tie, a list or a set made from it
    ("    s = {3, 1}\n    for x in s:\n        print(x)\n", "aot/set-order"),
    ("    s = {3, 1}\n    for x in sorted(s, key=lambda v: v % 2):\n        print(x)\n", "aot/set-order"),
    ("    s = {3, 1}\n    t = sorted(x * x for x in s)\n    print(t)\n", "aot/set-order"),
    ("    s = {3, 1}\n    for x in [y for y in s]:\n        print(x)\n", "aot/set-order"),
    # a tuple with a float element is not ordered by its elements (NaN), but for a dict's items the key decides
    ("    xs = [('a', 1.0)]\n    for n, v in sorted(xs):\n        print(n, v)\n", "NaN"),
    ("    xs = [1]\n    for x in [y * 2 for y in xs]:\n        print(x)\n", "bind it to a name first"),
])
def test_what_stays_refused(tmp_path: Path, body: str, needle: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, "def main() -> None:\n" + body + "\n\nif __name__ == '__main__':\n    main()\n"))
    assert needle in str(raised.value)


def _loop(source: str) -> ast.For:
    """The first `for` of the function after the hoist."""
    tree = ast.parse(source)
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    comprehensions.hoist_inline([(fn.name, fn)], loops=True)
    return next(s for s in fn.body if isinstance(s, ast.For))


def test_only_the_aot_mode_binds_the_header_of_a_loop():
    source = "def f(xs: list[int]) -> None:\n    for x in sorted(xs):\n        print(x)\n"
    assert isinstance(_loop(source).iter, ast.Name)
    tree = ast.parse(source)
    assert comprehensions.hoist_inline([("f", tree.body[0])]) == [] and ast.unparse(tree) == source.rstrip()


def test_the_verifier_lets_a_set_be_iterated_only_to_build_the_sorted_list(tmp_path: Path):
    source = "def f(s: set[int]) -> None:\n    for x in sorted(s):\n        print(x)\n"
    path = tmp_path / "prog.py"
    path.write_text(source)
    module = frontend.lower(path, aot=True)
    assert "f" in {f.name for f in verify.verify(module, aot=True)[0].functions}
    [fn] = module.functions

    def loops(body, change):
        return tuple(change(s) if isinstance(s, ir.ForDict) else s for s in body)

    for change in (lambda s: dataclasses.replace(s, sorted_after=False),
                   lambda s: dataclasses.replace(s, body=(*s.body, ir.Print((ir.Local(ir.Type.I64, s.key_var),))))):
        broken = dataclasses.replace(module, functions=(dataclasses.replace(fn, body=loops(fn.body, change)),))
        assert broken != module
        assert not verify.verify(broken, aot=True)[0].functions
