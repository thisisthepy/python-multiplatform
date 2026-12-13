"""TypedPython AOT (#443): an instance a statement made and nothing holds is released when the statement is over.

`stretch = check(make(depth))` makes a tree, counts it and binds a number. CPython drops the tree there. The generated C
kept it in the function's temporary until the function returned, so a program's peak memory held every such tree of
`main` at once (binary-trees at depth 16: 18.3 MiB, 9.9 MiB with this change). Design: docs/design/typedpython-aot.md
6.3.1, "Temporaries of a statement".

Covers:
  - the shapes: a call argument, two arguments, a method on a temporary, a field of a temporary, a comparison, an
    augmented assignment, an expression statement, inside `for`, an `if` and a `while` condition, a big integer result;
  - a statement that binds or stores the instance keeps it (a name, a list the callee appends to);
  - the generated C releases the temporary right after the statement, and not for a statement that binds an instance.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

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


SHAPES = """
    import sys


    class Node:
        left: "Node | None"
        right: "Node | None"
        tag: int
        items: list[int]

        def __init__(self, left: "Node | None", right: "Node | None", tag: int) -> None:
            self.left = left
            self.right = right
            self.tag = tag
            self.items = [tag, tag + 1]

        def weight(self) -> int:
            return self.tag * 3

        def bump(self) -> None:
            self.tag += 1

        def first(self) -> "Node":
            left: Node | None = self.left
            if left is None:
                return self
            return left


    def make(depth: int) -> Node:
        if depth > 0:
            return Node(make(depth - 1), make(depth - 1), depth)
        return Node(None, None, 0)


    def check(node: Node) -> int:
        left: Node | None = node.left
        right: Node | None = node.right
        if left is None or right is None:
            return 1
        return 1 + check(left) + check(right)


    def both(a: Node, b: Node) -> int:
        return check(a) * 100 + check(b)


    def ratio(a: Node) -> float:
        return check(a) / 2.0


    def keep(n: Node, into: list[Node]) -> int:
        into.append(n)
        return len(into)


    def main() -> None:
        n: int = int(sys.argv[1])
        a: int = check(make(n))
        b: int = both(make(2), make(3))
        c: float = ratio(make(4))
        d: bool = check(make(1)) > 2
        e: int = make(3).weight()
        f: int = len(make(5).items)
        g: int = make(2).first().tag
        kept: list[Node] = []
        h: int = keep(make(2), kept)
        h += keep(make(1), kept)
        make(3).bump()
        make(2)
        first: Node = make(3).first()
        total: int = 0
        for i in range(5):
            total += check(make(i))
            if check(make(i)) > 3:
                total += 1000
        while check(make(total % 3)) < 3 and total < 1100:
            total += 7
        big: int = (1 << 70) + make(3).weight()
        print(a, b, c, d, e, f, g, h, total, big)
        print(check(first), check(kept[0]), check(kept[1]), first.tag)


    if __name__ == "__main__":
        main()
"""

TREE = """
    import sys


    class Node:
        left: "Node | None"
        right: "Node | None"

        def __init__(self, left: "Node | None", right: "Node | None") -> None:
            self.left = left
            self.right = right


    def make(depth: int) -> Node:
        if depth > 0:
            return Node(make(depth - 1), make(depth - 1))
        return Node(None, None)


    def check(node: Node) -> int:
        left: Node | None = node.left
        right: Node | None = node.right
        if left is None or right is None:
            return 1
        return 1 + check(left) + check(right)


    def main() -> None:
        n: int = int(sys.argv[1])
        stretch: int = check(make(n + 1))
        kept: Node = make(n)
        print(stretch, check(kept))


    if __name__ == "__main__":
        main()
"""


def test_shapes_print_what_cpython_prints(tmp_path: Path) -> None:
    out = _same(tmp_path, SHAPES, ["6"])
    assert out.splitlines()[0].startswith("127 715 15.5 True 9 2 1 3 3057 ")


def test_tree_prints_what_cpython_prints(tmp_path: Path) -> None:
    assert _same(tmp_path, TREE, ["5"]) == "127 63\n"


def _main_body(c_source: str) -> list[str]:
    start = c_source.index("static int tpf_main(void)\n{")
    return c_source[start:c_source.index("\ntp_cleanup:", start)].splitlines()


def test_released_right_after_the_statement(tmp_path: Path) -> None:
    lines = [ln.strip() for ln in _main_body(aot.generate(_write(tmp_path, TREE)))]
    made = [i for i, ln in enumerate(lines) if ln.startswith("if (tpf_make(")]
    assert len(made) == 2
    first, second = made
    slot = lines[first].split("&")[1].split(")")[0]
    release = f"tpa_cls_Node_release({slot}); {slot} = NULL;"
    # `stretch = check(make(n + 1))`: the tree goes back before the next tree is made
    assert release in lines[first + 1:second]
    # `kept = make(n)` binds the instance: nothing releases its slot before the function's end
    kept_slot = lines[second].split("&")[1].split(")")[0]
    assert f"tpa_cls_Node_release({kept_slot}); {kept_slot} = NULL;" not in lines[second + 1:]
