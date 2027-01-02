"""TypedPython AOT (#443): ownership step 1, for instances of a class with no finalizer.

Two changes to the generated C, none to what a program does:
  - `return <call or constructor>` hands the caller the reference the temporary holds (no retain, and no release at
    the cleanup point);
  - the release of an instance takes the count down in line and calls `tpa_cls_C_dead` only when it reached zero.
Design: docs/design/typedpython-aot.md 6.3.1, "Ownership of instances, step 1".

Covers:
  - a returned constructor, a returned call, a call through two functions, a returned parameter, a returned local, a
    returned field, a recursive builder, a method that returns a new instance, a cycle (collector), a list field;
  - the generated C: the moved return, the retained return of a name, the in-line release and its `_dead` function;
  - a class with a finalizer keeps its own release; a program whose only class has a finalizer and that has no str
    value builds (it did not: the entry's `tpa_exit_pending` is in tp_aot_str.h, which was not included).
"""
from __future__ import annotations

import os
import re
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


PROGRAM = """
    import sys


    class Leaf:
        value: int

        def __init__(self, value: int) -> None:
            self.value = value


    class Pair:
        first: Leaf
        second: "Pair | None"
        leaves: list[Leaf]

        def __init__(self, first: Leaf, second: "Pair | None") -> None:
            self.first = first
            self.second = second
            self.leaves = [first]

        def head(self) -> Leaf:
            return self.first

        def fresh(self) -> Leaf:
            return Leaf(self.first.value + 100)


    class Ring:
        value: int
        other: "Ring | None"

        def __init__(self, value: int) -> None:
            self.value = value
            self.other = None


    def leaf(n: int) -> Leaf:
        return Leaf(n)


    def relay(n: int) -> Leaf:
        return leaf(n + 1)


    def pick(n: int, keep: Leaf) -> Leaf:
        if n % 2 == 0:
            return Leaf(n)
        if n % 3 == 0:
            return keep
        made: Leaf = Leaf(n * 2)
        return made


    def chain(n: int) -> Pair:
        if n == 0:
            return Pair(Leaf(0), None)
        return Pair(relay(n), chain(n - 1))


    def total(p: Pair) -> int:
        s: int = 0
        cur: Pair | None = p
        while cur is not None:
            s += cur.first.value + len(cur.leaves)
            cur = cur.second
        return s


    def ring(n: int) -> Ring:
        a: Ring = Ring(n)
        b: Ring = Ring(n + 1)
        a.other = b
        b.other = a
        return a


    def other_of(r: Ring) -> Ring:
        o: Ring | None = r.other
        if o is None:
            return Ring(-1)
        return o


    def main() -> None:
        n: int = int(sys.argv[1])
        keep: Leaf = Leaf(7)
        acc: int = 0
        for i in range(n):
            acc += pick(i, keep).value
            acc += relay(i).value
        p: Pair = chain(n)
        q: Pair = chain(3)
        acc += total(p) + total(q) + total(chain(5))
        acc += p.head().value + p.fresh().value + chain(2).fresh().value
        rings: int = 0
        for i in range(n):
            rings += other_of(ring(i)).value + other_of(Ring(i)).value
        deep: Pair = chain(n * 20)
        print(acc, rings, keep.value, total(deep), q.first.value)


    if __name__ == "__main__":
        main()
"""

WITH_DEL = """
    class Res:
        tag: int

        def __init__(self, tag: int) -> None:
            self.tag = tag

        def __del__(self) -> None:
            print("del", self.tag)


    def make(tag: int) -> Res:
        return Res(tag)


    def main() -> None:
        r: Res = make(1)
        print(r.tag)
        print(make(2).tag)


    if __name__ == "__main__":
        main()
"""


def _function(c_source: str, name: str) -> str:
    start = c_source.index(f"\nstatic int {name}(", c_source.index(f"static int {name}(") + 1)
    return c_source[start:c_source.index("\n}\n", start)]


@pytest.mark.collector
def test_program_prints_what_cpython_prints(tmp_path: Path) -> None:
    p = _write(tmp_path, PROGRAM)
    exe = aot.build(p, tmp_path / "prog_bin")
    for arg in ("40", "9", "0"):
        cp = subprocess.run([sys.executable, str(p), arg], capture_output=True, text=True)
        r = _run_aot(exe, [arg])
        assert cp.returncode == 0, cp.stderr
        assert (r.returncode, r.stdout, r.stderr) == (0, cp.stdout, ""), r.stderr
        if arg == "40":
            assert r.stdout == "2980 780 7 322001 4\n"


@pytest.mark.collector
def test_a_returned_call_result_is_moved_and_a_returned_name_is_retained(tmp_path: Path) -> None:
    c_source = aot.generate(_write(tmp_path, PROGRAM))
    leaf = _function(c_source, "tpf_leaf")                 # return Leaf(n)
    assert re.search(r"\*out = (t\d+); \1 = NULL;", leaf) and "tpa_cls_Leaf_retain" not in leaf
    relay = _function(c_source, "tpf_relay")               # return leaf(n + 1)
    assert re.search(r"\*out = (t\d+); \1 = NULL;", relay) and "tpa_cls_Leaf_retain" not in relay
    pick = _function(c_source, "tpf_pick")                 # one moved return, a parameter and a local retained
    assert len(re.findall(r"\*out = (t\d+); \1 = NULL;", pick)) == 1
    assert pick.count("tpa_cls_Leaf_retain(") >= 2
    head = _function(c_source, "tpf_Pair_x2e_head")        # return self.first: one reference, for the caller. `first`
    # is set in `__init__` only and `Pair` forms no cycle (#735), so the read itself takes none
    assert head.count("tpa_cls_Leaf_retain(") == 1 and "release(" not in head


@pytest.mark.collector
def test_the_release_is_in_line_and_the_zero_path_is_a_function(tmp_path: Path) -> None:
    c_source = aot.generate(_write(tmp_path, PROGRAM))
    for cls in ("Leaf", "Pair", "Ring"):
        assert (f"static inline void tpa_cls_{cls}_release(tpa_cls_{cls} *p) "
                f"{{ if (p != NULL && TPA_RC_DEC_IS_ZERO(p)) {{ tpa_cls_{cls}_dead(p); }} }}") in c_source
        assert f"\nstatic void tpa_cls_{cls}_dead(tpa_cls_{cls} *p)\n{{" in c_source


def test_a_class_with_a_finalizer_keeps_its_release(tmp_path: Path) -> None:
    p = _write(tmp_path, WITH_DEL)
    c_source = aot.generate(p)
    assert "tpa_cls_Res_dead" not in c_source
    assert "static void tpa_cls_Res_release(tpa_cls_Res *p)\n{" in c_source
    exe = aot.build(p, tmp_path / "prog_bin")
    cp = subprocess.run([sys.executable, str(p)], capture_output=True, text=True)
    r = _run_aot(exe, [])
    assert (r.returncode, r.stdout, r.stderr) == (0, cp.stdout, ""), r.stderr
