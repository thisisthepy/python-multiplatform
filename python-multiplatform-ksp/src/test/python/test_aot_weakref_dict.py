"""#735, AOT mode: a dict of a class that is referenced weakly. A weak reference shows when its object dies, so the dict gives its
values up where CPython does. Red before: `aot/del-container-op`."""
from __future__ import annotations

from pathlib import Path

import pytest

from typedpython import aot

from test_aot_weakref import _same, _source

NODE = """
    import sys
    import weakref


    class Node:
        name: str
        parent: "weakref.ref[Node] | None"
        children: "dict[str, Node]"

        def __init__(self, name: str) -> None:
            self.name = name
            self.parent = None
            self.children = {}

        def add(self, name: str) -> None:
            child = Node(name)
            child.parent = weakref.ref(self)
            self.children[name] = child

        def total(self) -> int:
            n = 1
            for c in self.children.values():
                n += c.total()
            return n


    def path(node: Node) -> str:
        r = node.parent
        if r is None:
            return node.name
        up = r()
        if up is None:
            return "?/" + node.name
        return path(up) + "/" + node.name


    def alive(r: "weakref.ref[Node]") -> bool:
        return r() is not None

"""

PROGRAMS = {
    "tree": """
    def main() -> None:
        root = Node("root")
        root.add("a")
        root.add("b")
        root.add("c")
        root.children["b"].add("d")
        print(root.total(), len(root.children), "b" in root.children, "x" in root.children)
        for name, c in root.children.items():
            print(name, path(c), c.total())
        d = root.children["b"].children["d"]
        print(path(d))
        root = Node("other")
        print(path(d), root.total())
    """,
    "delete": """
    def main() -> None:
        root = Node("root")
        root.add("a")
        root.add("b")
        root.add("c")
        root.add("d")
        a = weakref.ref(root.children["a"])
        b = weakref.ref(root.children["b"])
        c = weakref.ref(root.children["c"])
        d = weakref.ref(root.children["d"])
        del root.children["a"]
        print(alive(a), alive(b))
        root.children["b"] = Node("new")
        print(alive(b), root.children["b"].name)
        kept = root.children.pop("c")
        print(alive(c), kept.name)
        kept = root.children["b"]
        print(alive(c), kept.name)
        root.children.clear()
        print(alive(d), len(root.children))
    """,
    "update, popitem and the keys": """
    def main() -> None:
        first: dict[str, Node] = {"b": Node("b"), "a": Node("a")}
        second: dict[str, Node] = {"c": Node("c"), "a": Node("old")}
        old = weakref.ref(second["a"])
        r = weakref.ref(first["a"])
        second.update(first)
        names = sorted(second)
        print(alive(old), len(names), names[0])
        first = {}
        print(alive(r), len(first))
        k, v = second.popitem()
        print(k, v.name, alive(r))
        k, v = second.popitem()
        print(k, v.name, alive(r))
        second["z"] = second.pop("c")
        print(len(second), "z" in second)
    """,
    "a dict in a name": """
    def fill(n: int) -> int:
        table: dict[int, Node] = {}
        last: "weakref.ref[Node] | None" = None
        for i in range(n):
            fresh = Node(str(i))
            table[i % 3] = fresh
            last = weakref.ref(fresh)
        found = table.get(7)
        print(found is None, len(table))
        one = table.get(1)
        if one is not None:
            print(one.name)
        r = weakref.ref(table[0])
        table = {}
        print(alive(r))
        if last is not None:
            print(alive(last))
        return n


    def main() -> None:
        print(fill(8))
    """,
    "gone with its function": """
    def make() -> "weakref.ref[Node]":
        table: dict[str, Node] = {}
        table["x"] = Node("x")
        return weakref.ref(table["x"])


    def main() -> None:
        print(alive(make()))
    """,
    "break": """
    def first(node: Node, letter: str) -> str:
        for name, c in node.children.items():
            if c.name == letter:
                found = name
                break
        else:
            return "none"
        node.children = {}
        return found


    def main() -> None:
        root = Node("root")
        root.add("a")
        root.add("b")
        root.add("c")
        r = weakref.ref(root.children["c"])
        print(first(root, "x"), alive(r), first(root, "b"), alive(r))
    """,
    "a failure is seen from the handler": """
    class Seen:
        ref: "weakref.ref[Node] | None"

        def __init__(self) -> None:
            self.ref = None

        def there(self) -> bool:
            r = self.ref
            return r is not None and r() is not None


    def broken(seen: Seen, key: str) -> int:
        table: dict[str, Node] = {}
        table["x"] = Node("x")
        seen.ref = weakref.ref(table["x"])
        return len(table[key].name)


    def main() -> None:
        seen = Seen()
        print(broken(seen, "x"), seen.there())
        try:
            broken(seen, "y")
        except KeyError:
            print("KeyError", seen.there())
        print(seen.there())
    """,
}


@pytest.mark.parametrize("name", PROGRAMS)
def test_it_prints_what_cpython_prints(tmp_path: Path, name: str):
    _same(tmp_path, NODE + PROGRAMS[name])


REFUSED = {
    "a copy": ("""
    def main() -> None:
        root = Node("root")
        root.add("a")
        other = root.children.copy()
        print(len(other))
    """, "made by an expression"),
    "a parameter": ("""
    def count(table: dict[str, Node]) -> int:
        return len(table)


    def main() -> None:
        root = Node("root")
        root.add("a")
        print(count(root.children))
    """, "as a parameter or a result"),
    "a loop beside a try": ("""
    def names(node: Node) -> int:
        n = 0
        for c in node.children.values():
            try:
                n += int(c.name)
            except ValueError:
                n += 1
        return n


    def main() -> None:
        root = Node("root")
        root.add("a")
        print(names(root))
    """, "move the loop to a function of its own"),
}


@pytest.mark.parametrize("name", REFUSED)
def test_what_is_not_exact_is_refused(tmp_path: Path, name: str):
    program, message = REFUSED[name]
    with pytest.raises(aot.AotError) as e:
        aot.generate(_source(tmp_path, NODE + program))
    assert [f for f in e.value.findings if f.rule == "aot/del-container-op" and message in f.message], e.value
