"""AOT mode: what happens inside a loop over a dict, and inside the nodes of a dict or a set, is seen by the class and the
placement analyses (found while working on #735). Red before: a cycle made only in such a loop was never collected, an object
stored only there was taken for one that never leaves its function (the C did not compile), and a `sys.exit` behind a dict key was
missed in `__del__`."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from typedpython import aot


def _same(tmp_path: Path, src: str) -> str:
    p = tmp_path / "prog.py"
    p.write_text(src.lstrip())
    c = aot.generate(p)
    exe = aot.build(p, tmp_path / "bin")
    want = subprocess.run([sys.executable, str(p)], capture_output=True, text=True, check=True).stdout
    got = subprocess.run([str(exe)], capture_output=True, text=True, env={**os.environ, "MallocScribble": "1"})
    assert (got.returncode, got.stdout, got.stderr) == (0, want, "")
    return c


@pytest.mark.collector
def test_a_field_changed_only_in_a_loop_over_a_dict_is_a_changing_field(tmp_path: Path):
    assert "tpa_gc_track" in _same(tmp_path, """
class P:
    name: str
    def __init__(self, name: str) -> None:
        self.name = name
class Node:
    n: int
    p: P
    to: "Node | None"
    def __init__(self, n: int, p: P) -> None:
        self.n = n
        self.p = p
        self.to = None
def change(d: dict[int, Node]) -> None:
    for k, v in d.items():
        v.p = P("new" + str(k))
        v.to = v
def main() -> None:
    total = 0
    for i in range(3):
        d = {i: Node(i, P("old"))}
        x: Node = d[i]
        q: P = x.p
        change(d)
        print(q.name, x.p.name, x.to is x)
        total += len(q.name)
    print(total)
if __name__ == "__main__":
    main()
""")


def test_an_object_stored_only_in_a_loop_over_a_dict_leaves_its_function(tmp_path: Path):
    _same(tmp_path, """
class P:
    n: int
    def __init__(self, n: int) -> None:
        self.n = n
class Box:
    p: P | None
    def __init__(self) -> None:
        self.p = None
def fill(d: dict[int, Box], i: int) -> int:
    p = P(i * 10)
    for k, b in d.items():
        b.p = p
    return p.n
def take(d: dict[int, Box], i: int) -> int:
    for b in d.values():
        q = b.p
        fill(d, i)
        if q is not None:
            return q.n
    return -1
def show(d: dict[int, Box]) -> None:
    for b in d.values():
        p = b.p
        if p is not None:
            print(p.n)
def main() -> None:
    d = {1: Box(), 2: Box()}
    for i in range(3):
        print(fill(d, i))
        show(d)
        print(take(d, i + 7))
if __name__ == "__main__":
    main()
""")


def test_an_exit_behind_a_dict_key_is_found_in_a_finalizer(tmp_path: Path):
    p = tmp_path / "prog.py"
    p.write_text("""
import sys
def key(n: int) -> int:
    if n > 3:
        sys.exit(1)
    return n
class Res:
    n: int
    def __init__(self, n: int) -> None:
        self.n = n
    def __del__(self) -> None:
        d: dict[int, int] = {}
        d[key(self.n)] = 1
def main() -> None:
    Res(1)
if __name__ == "__main__":
    main()
""".lstrip())
    with pytest.raises(aot.AotError) as e:
        aot.generate(p)
    assert "aot/del-exit" in str(e.value)
