"""#735, AOT mode: only a field that leads back to its own class can close a reference cycle. Another field of such a class may
change (a name, a count) without the cycle collector being compiled in. Red before: any reference field that changed
after `__init__` made the class cyclic-capable, and the reason named that field."""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from typedpython import aot
from typedpython.aot import classes


def _source(tmp_path: Path, src: str) -> Path:
    p = tmp_path / "prog.py"
    p.write_text(textwrap.dedent(src).lstrip() + '\n\nif __name__ == "__main__":\n    main()\n')
    return p


def _cyclic(src: Path, monkeypatch) -> dict[str, str]:
    """The classes the collector tracks, each with its reason."""
    found: dict[str, str] = {}
    real = classes.analyze_classes

    def analyze(*args, **kwargs):
        got = real(*args, **kwargs)
        found.update(got.cycle_reasons)
        return got

    monkeypatch.setattr(classes, "analyze_classes", analyze)
    assert ("tpa_gc_head" in aot.generate(src)) is bool(found)
    return found


TREE = """
    class Tree:
        name: str
        size: int
        left: "Tree | None"

        def __init__(self, name: str, left: "Tree | None") -> None:
            self.name = name
            self.size = 1
            self.left = left


    def rename(t: Tree, name: str) -> None:
        t.name = name
        t.size = t.size * 10 ** 30


    def main() -> None:
        t = Tree("leaf", None)
        for i in range(3):
            t = Tree("n" + str(i), t)
            rename(t, t.name + "!")
        at: Tree | None = t
        while at is not None:
            print(at.name, at.size)
            at = at.left
"""


def test_a_field_that_does_not_lead_back_may_change_without_the_collector(tmp_path: Path):
    src = _source(tmp_path, TREE)
    c = aot.generate(src)
    assert "tpa_gc_head" not in c and "tp_aot_gc.h" not in c
    exe = aot.build(src, tmp_path / "bin")
    want = subprocess.run([sys.executable, str(src)], capture_output=True, text=True, check=True).stdout
    assert subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout == want


PAIR = """
    class A:
        tag: str
        b: "B"

        def __init__(self, tag: str, b: "B") -> None:
            self.tag = tag
            self.b = b


    class B:
        tag: str
        a: "A | None"

        def __init__(self, tag: str) -> None:
            self.tag = tag
            self.a = None


    def main() -> None:
        b = B("b")
        a = A("a", b)
        b.tag = "c"
        %s
        print(a.b.tag)
"""


@pytest.mark.collector
@pytest.mark.parametrize("line, tracked", [("a.tag = 'd'", False), ("b.a = a", True)])
def test_two_classes_are_tracked_when_one_field_between_them_changes(tmp_path: Path, monkeypatch, line: str, tracked: bool):
    found = _cyclic(_source(tmp_path, PAIR % line), monkeypatch)
    assert sorted(found) == (["A", "B"] if tracked else [])
    assert all("field `B.a` is mutated outside `__init__` in `main`" in why for why in found.values())


@pytest.mark.collector
@pytest.mark.parametrize("kind, empty, put", [
    ('"list[Node]"', "[]", "a.to.append(b)"),
    ('"dict[int, Node]"', "{}", "a.to[1] = b"),
])
def test_a_container_of_the_own_class_can_close_a_cycle(tmp_path: Path, monkeypatch, kind: str, empty: str, put: str):
    found = _cyclic(_source(tmp_path, f"""
        class Node:
            n: int
            to: {kind}

            def __init__(self, n: int) -> None:
                self.n = n
                self.to = {empty}


        def link(a: Node, b: Node) -> None:
            {put}


        def main() -> None:
            a = Node(1)
            b = Node(2)
            link(a, b)
            link(b, a)
            print(a.n, len(a.to))
    """), monkeypatch)
    assert found == {"Node": "field `Node.to` is a container, which can change after `__init__`"}


@pytest.mark.collector
def test_self_stored_in_init_is_a_cycle(tmp_path: Path, monkeypatch):
    found = _cyclic(_source(tmp_path, """
        class Ring:
            n: int
            to: "Ring | None"

            def __init__(self, n: int) -> None:
                self.n = n
                self.to = self


        def show(r: Ring) -> None:
            print(r.n)


        def main() -> None:
            r = Ring(1)
            show(r)
            print(r.to is r)
    """), monkeypatch)
    assert found == {"Ring": "`self` is stored into `Ring.to` in `Ring.__init__`"}
