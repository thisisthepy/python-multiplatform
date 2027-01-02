"""TypedPython AOT (#443): a field or a method of an instance that is not a name.

Before this change the AOT mode read an attribute of a NAME only: `xs[i].count`, `d[k].count`, `a.b.c` and
`make().count` were `aot/attribute`, a method call on them was `aot/call`, and `obj.count += 1` was `aot/assign` even
for a name (`self.count += by`). Design: docs/design/typedpython-aot.md 4.3.2, "A field of an instance that is not a
name".

Covers:
  - reads: an item of a list of instances, a value of a dict of instances, a field that holds an instance, the result
    of a call, to any depth; an IndexError and a KeyError of the object leave the statement as in CPython;
  - stores `<expr>.field = v`: CPython evaluates the value, then the object (the order of the prints);
  - method calls `<expr>.m(args)`: the receiver once, before the arguments;
  - `obj.field op= v` of an int, float or str field, through a name and through an expression: the object once;
  - list, dict and str fields reached through a chain (`r.nodes[1].tags.append(x)`, `r.by_key[2].table["x"] += 2`);
  - a cyclic structure built and walked through chains is collected (`-DTPA_GC_STATS`, default trigger and stress);
  - four threads reading and writing fields through chains;
  - the refusals: an object that may be None (`a.next.key`, `d.get(k).key`, a call declared `-> C | None`), a field
    the class does not have, an augmented assignment to a list field;
  - a class with a finalizer: a field read or stored through a call result releases the temporary where CPython does;
    a method call or `op=` on such a temporary is refused with the reason;
  - an int stored into a float field is refused (it was converted, and `print(o.ratio)` wrote `2.0` where CPython
    writes `2`).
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

STATS = re.compile(r"^tpa_gc: collections=(\d+) freed=(\d+) exit_freed=(\d+) remaining=(\d+)$", re.M)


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


READS = """
    class Leaf:
        __slots__ = ("name", "count")
        name: str
        count: int

        def __init__(self, name: str, count: int) -> None:
            self.name = name
            self.count = count


    class Box:
        __slots__ = ("leaf", "items", "table", "maybe")
        leaf: Leaf
        items: list[Leaf]
        table: dict[str, Leaf]
        maybe: "Leaf | None"

        def __init__(self, leaf: Leaf) -> None:
            self.leaf = leaf
            self.items = [leaf, Leaf("second", 2)]
            self.table = {"k": leaf}
            self.maybe = None


    def make(n: int) -> Leaf:
        print("make", n)
        return Leaf("made", n)


    def main() -> None:
        xs: list[Leaf] = [Leaf("a", 1), Leaf("b", 2)]
        d: dict[str, Leaf] = {"x": xs[1]}
        b: Box = Box(xs[0])
        print(xs[0].name, xs[1].count, d["x"].name, d["x"].count + xs[0].count)
        print(b.leaf.name, b.leaf.count, make(7).count, make(8).name)
        print(d.get("zz", xs[0]).name, d.pop("x").count, d.setdefault("y", xs[1]).name)
        i: int = 1
        print(xs[i].name + "!", len(xs[i - 1].name), xs[-1].count * 2)
        total: int = 0
        for k in range(2):
            total += xs[k].count
        print(total)
        try:
            print(xs[5].name)
        except IndexError as e1:
            print("IndexError", e1)
        try:
            print(d["nope"].name)
        except KeyError as e2:
            print("KeyError", e2)
        print(make(1).count + make(2).count, xs[0].count - xs[1].count)


    if __name__ == "__main__":
        main()
"""

CHAINS = """
    class Node:
        __slots__ = ("key", "next", "peer")
        key: int
        next: "Node | None"
        peer: "Node | None"

        def __init__(self, key: int) -> None:
            self.key = key
            self.next = None
            self.peer = None


    class Pair:
        __slots__ = ("left", "right")
        left: Node
        right: Node

        def __init__(self, left: Node, right: Node) -> None:
            self.left = left
            self.right = right


    class Tree:
        __slots__ = ("pair", "depth")
        pair: Pair
        depth: int

        def __init__(self, pair: Pair, depth: int) -> None:
            self.pair = pair
            self.depth = depth


    def main() -> None:
        t: Tree = Tree(Pair(Node(1), Node(2)), 3)
        t.pair.left.next = t.pair.right
        print(t.pair.left.key, t.pair.right.key, t.depth, t.pair.left.key + t.pair.right.key)
        n: Node | None = t.pair.left.next
        if n is not None:
            print(n.key)
        t.pair.right.key = 20
        t.pair = Pair(t.pair.right, t.pair.left)
        print(t.pair.left.key, t.pair.right.key)
        ts: list[Tree] = [t]
        ts[0].depth = 9
        ts[0].pair.left.key = 21
        print(ts[0].depth, t.pair.left.key)


    if __name__ == "__main__":
        main()
"""

ORDER = """
    class Leaf:
        __slots__ = ("name", "count", "ratio")
        name: str
        count: int
        ratio: float

        def __init__(self, name: str, count: int) -> None:
            self.name = name
            self.count = count
            self.ratio = 0.5

        def bump(self, by: int) -> int:
            self.count += by
            return self.count


    class Box:
        __slots__ = ("leaf", "items")
        leaf: Leaf
        items: list[Leaf]

        def __init__(self, leaf: Leaf) -> None:
            self.leaf = leaf
            self.items = [leaf, Leaf("second", 2)]


    def pick(xs: list[Leaf], i: int) -> Leaf:
        print("pick", i)
        return xs[i]


    def val(n: int) -> int:
        print("val", n)
        return n


    def main() -> None:
        xs: list[Leaf] = [Leaf("a", 1), Leaf("b", 2)]
        b: Box = Box(xs[0])
        d: dict[int, Leaf] = {1: xs[0], 2: xs[1]}
        pick(xs, 1).count = val(5)
        xs[val(0)].count = val(6)
        b.items[1].name = "renamed" + str(val(7))
        b.leaf.ratio = 2.5
        d[2].count = d[1].count + 1
        print(xs[0].count, xs[1].count, b.items[1].name, b.leaf.ratio, d[2].count)
        print(xs[0].bump(3), b.leaf.bump(1), d[2].bump(10), b.items[1].bump(2), pick(xs, 0).bump(1))
        xs[1].count += 4
        b.leaf.count -= 1
        d[1].name += "+"
        print(xs[1].count, b.leaf.count, d[1].name)
        try:
            xs[9].count = val(8)
        except IndexError as e:
            print("IndexError", e)
        try:
            d[9].count = val(9)
        except KeyError as e2:
            print("KeyError", e2)


    if __name__ == "__main__":
        main()
"""

CONTAINERS = """
    import sys


    class Node:
        __slots__ = ("key", "next", "tags", "table", "nums")
        key: int
        next: "Node | None"
        tags: list[str]
        table: dict[str, int]
        nums: list[int]

        def __init__(self, key: int) -> None:
            self.key = key
            self.next = None
            self.tags = []
            self.table = {}
            ns: list[int] = [key]
            self.nums = ns

        def tail(self) -> "Node":
            n: Node = self
            while True:
                m: Node | None = n.next
                if m is None:
                    return n
                n = m


    class Ring:
        __slots__ = ("nodes", "head", "by_key")
        nodes: list[Node]
        head: Node
        by_key: dict[int, Node]

        def __init__(self, n: int) -> None:
            self.nodes = []
            self.by_key = {}
            i: int = 0
            while i < n:
                node: Node = Node(i)
                self.nodes.append(node)
                self.by_key[i] = node
                i += 1
            self.head = self.nodes[0]
            j: int = 0
            while j < n:
                self.nodes[j].next = self.nodes[(j + 1) % n]
                j += 1


    def run(n: int) -> int:
        r: Ring = Ring(n)
        r.nodes[1].tags.append("one")
        r.nodes[1].tags.append("uno")
        r.by_key[2].table["x"] = 5
        r.by_key[2].table["x"] += 2
        print(len(r.nodes[1].tags), r.nodes[1].tags[1], r.by_key[2].table["x"])
        print(",".join(r.nodes[1].tags), "x" in r.by_key[2].table)
        total: int = 0
        for t in r.nodes[1].tags:
            total += len(t)
        for k, v in r.by_key[2].table.items():
            total += v + len(k)
        k2: int = 0
        while k2 < n:
            r.nodes[k2].key += k2
            total += r.by_key[k2].key
            k2 += 1
        r.nodes[n - 1].next = None
        print(r.head.tail().key, r.nodes[0].tail().tags)
        r.nodes[n - 1].next = r.head
        return total


    def main() -> None:
        n: int = int(sys.argv[1]) if len(sys.argv) > 1 else 5
        acc: int = 0
        for _ in range(n):
            acc += run(5)
        print(acc)


    if __name__ == "__main__":
        main()
"""

THREADS = """
    import sys
    import threading


    class Leaf:
        __slots__ = ("name", "count")
        name: str
        count: int

        def __init__(self, name: str, count: int) -> None:
            self.name = name
            self.count = count

        def bump(self) -> int:
            self.count += 1
            return self.count


    class Box:
        __slots__ = ("leaf", "items")
        leaf: Leaf
        items: list[Leaf]

        def __init__(self, n: int) -> None:
            self.leaf = Leaf("shared", 0)
            self.items = []
            for i in range(n):
                self.items.append(Leaf("i", i))


    def work(b: Box, d: dict[int, Leaf], me: int, n: int, seen: list[int]) -> None:
        acc: int = 0
        for i in range(n):
            b.items[me].count += 1
            b.items[me].name = "t" + str(i % 3)
            acc += len(b.leaf.name) + b.items[(me + 1) % 4].count % 2
            d[me].bump()
            acc += d[(me + 1) % 4].count % 2 + len(b.items[(me + 2) % 4].name)
            if i % 50 == 0:
                b.leaf.name = "s" + str(me)
        seen.append(acc % 2)


    def main() -> None:
        n: int = int(sys.argv[1])
        b: Box = Box(4)
        d: dict[int, Leaf] = {}
        for k in range(4):
            d[k] = Leaf("d", 0)
        seen: list[int] = []
        ts: list[threading.Thread] = []
        for k in range(4):
            ts.append(threading.Thread(target=work, args=(b, d, k, n, seen)))
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        total: int = 0
        for k in range(4):
            total += b.items[k].count + d[k].count
        print(total, len(seen), len(b.leaf.name))


    if __name__ == "__main__":
        main()
"""

NONE = """
    class Node:
        __slots__ = ("key", "next")
        key: int
        next: "Node | None"

        def __init__(self, key: int) -> None:
            self.key = key
            self.next = None

        def get(self) -> int:
            return self.key


    def find(d: dict[int, Node], k: int) -> "Node | None":
        return d.get(k)


    def main() -> None:
        a: Node = Node(1)
        d: dict[int, Node] = {1: a}
        print(CASE)


    if __name__ == "__main__":
        main()
"""

FLOAT = """
    class Leaf:
        __slots__ = ("ratio", "items")
        ratio: float
        items: list[str]

        def __init__(self) -> None:
            self.ratio = 0.5
            self.items = []


    def main() -> None:
        a: Leaf = Leaf()
        xs: list[Leaf] = [a]
        STATEMENT
        print(a.ratio)


    if __name__ == "__main__":
        main()
"""

FINALIZER = """
    class Res:
        __slots__ = ("name", "count")
        name: str
        count: int

        def __init__(self, name: str, count: int) -> None:
            self.name = name
            self.count = count

        def __del__(self) -> None:
            print("del", self.name, self.count)

        def touch(self, by: int) -> int:
            self.count += by
            return self.count


    def make(name: str) -> Res:
        print("make", name)
        return Res(name, 0)


    def val(n: int) -> int:
        print("val", n)
        return n


    def main() -> None:
        BODY


    if __name__ == "__main__":
        main()
"""


def test_reads_through_items_values_fields_and_calls(tmp_path: Path):
    out = _same(tmp_path, READS)
    assert out.splitlines()[0] == "a 2 b 3"
    assert "IndexError list index out of range" in out and "KeyError 'nope'" in out


@pytest.mark.collector
def test_chains_of_fields_read_and_stored(tmp_path: Path):
    assert _same(tmp_path, CHAINS).splitlines() == ["1 2 3 3", "2", "20 1", "9 21"]


def test_the_value_is_evaluated_before_the_object_and_a_receiver_before_its_arguments(tmp_path: Path):
    assert _same(tmp_path, ORDER).splitlines() == [
        "val 5", "pick 1",                      # `pick(xs, 1).count = val(5)`: the value, then the object
        "val 6", "val 0", "val 7",
        "6 7 renamed7 2.5 7",
        "pick 0",                               # the receivers and arguments of the five calls, left to right
        "9 10 17 4 11",
        "21 10 a+",                             # `op=` through an item, a field and a dict value
        "val 8", "IndexError list index out of range",
        "val 9", "KeyError 9",
    ]


@pytest.mark.collector
def test_list_dict_and_str_fields_through_a_chain(tmp_path: Path):
    out = _same(tmp_path, CONTAINERS, ["3"])
    assert out.splitlines()[0] == "2 uno 7"


@pytest.mark.collector
@pytest.mark.parametrize("stress", [False, True])
def test_a_ring_built_through_chains_is_collected(tmp_path: Path, stress: bool):
    p = _write(tmp_path, CONTAINERS)
    defines = ("TPA_GC_STATS",) + (("TPA_GC_STRESS",) if stress else ())
    exe = aot.build(p, tmp_path / "ring_bin", defines=defines)
    r = _run_aot(exe, ["20"])
    assert r.returncode == 0, r.stderr
    m = STATS.search(r.stderr)
    assert m is not None, r.stderr
    collections, freed, exit_freed, remaining = (int(x) for x in m.groups())
    assert remaining == 0 and freed + exit_freed == 100                     # 20 rings of 5 nodes
    if stress:
        assert collections > 0 and freed > 0


def test_four_threads_read_and_write_fields_through_chains(tmp_path: Path):
    assert _same(tmp_path, THREADS, ["500"]).split()[:2] == ["4006", "4"]


@pytest.mark.parametrize("case", ["a.next.key", "d.get(5).key", "find(d, 1).key", "a.next.get()", "d.get(1).get()"])
def test_an_object_that_may_be_none_is_refused(tmp_path: Path, case: str):
    msg = _messages(tmp_path, NONE.replace("CASE", case))
    assert "aot/optional" in msg and "bind it to a name" in msg and "is not None" in msg


def test_a_field_the_class_does_not_have_is_refused(tmp_path: Path):
    assert "aot/attribute" in _messages(tmp_path, NONE.replace("CASE", "d[1].missing"))


@pytest.mark.parametrize("statement", ["a.ratio = 2", "xs[0].ratio = 2"])
def test_an_int_is_not_stored_into_a_float_field(tmp_path: Path, statement: str):
    msg = _messages(tmp_path, FLOAT.replace("STATEMENT", statement))
    assert "the field `Leaf.ratio` is float" in msg and "CPython keeps an int there" in msg


@pytest.mark.parametrize("statement, text", [("a.ratio += 1", "1.5"), ("xs[0].ratio *= 3", "1.5"),
                                             ("xs[0].ratio = 2.0", "2.0")])
def test_a_float_field_takes_a_float(tmp_path: Path, statement: str, text: str):
    assert _same(tmp_path, FLOAT.replace("STATEMENT", statement)) == text + "\n"


def test_an_augmented_assignment_to_a_list_field_is_refused(tmp_path: Path):
    msg = _messages(tmp_path, FLOAT.replace("STATEMENT", 'a.items += ["x"]'))
    assert "an augmented assignment to a field is of an int, a float or a str field" in msg


def test_a_temporary_with_a_finalizer_is_released_where_cpython_releases_it(tmp_path: Path):
    body = 'print(make("tmp").name)\n        print("a")\n        make("tmp3").count = val(4)\n        print("c")'
    assert _same(tmp_path, FINALIZER.replace("BODY", body)).splitlines() == [
        "make tmp", "del tmp 0", "tmp", "a", "val 4", "make tmp3", "del tmp3 4", "c"]


def test_a_named_instance_with_a_finalizer_takes_an_augmented_assignment(tmp_path: Path):
    body = 'r: Res = Res("named", 1)\n        r.count += 2\n        print(r.touch(1))'
    assert _same(tmp_path, FINALIZER.replace("BODY", body)).splitlines() == ["4", "del named 4"]


@pytest.mark.parametrize("body, what", [
    ('print(make("t").touch(val(2)))', "the receiver of a method call"),
    ('make("t").count += val(5)', "the object of an augmented assignment"),
])
def test_a_method_or_an_augmented_assignment_on_an_unnamed_instance_with_a_finalizer_is_refused(
        tmp_path: Path, body: str, what: str):
    msg = _messages(tmp_path, FINALIZER.replace("BODY", body))
    assert what in msg and "has or reaches a finalizer" in msg and "bind it to a name first" in msg
