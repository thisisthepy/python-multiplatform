"""#735, AOT mode: `weakref.ref`, the way to keep a reference back without closing a cycle. Each program prints the same in
CPython and as a binary. Red before: `import weakref` was refused (`aot/import`)."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from typedpython import aot


def _source(tmp_path: Path, src: str) -> Path:
    p = tmp_path / "prog.py"
    p.write_text(textwrap.dedent(src).lstrip() + '\n\nif __name__ == "__main__":\n    main()\n')
    return p


def _same(tmp_path: Path, src: str) -> str:
    p = _source(tmp_path, src)
    c = aot.generate(p)
    assert "tpa_gc_head" not in c                       # a weak reference closes no cycle
    exe = aot.build(p, tmp_path / "bin")
    want = subprocess.run([sys.executable, str(p)], capture_output=True, text=True, check=True).stdout
    env = {**os.environ, "ASAN_OPTIONS": "abort_on_error=0", "MallocScribble": "1", "MallocPreScribble": "1"}
    got = subprocess.run([str(exe)], capture_output=True, text=True, env=env)
    assert (got.returncode, got.stderr) == (0, ""), got.stderr
    assert got.stdout == want
    return want


OWNER = """
    import weakref


    class Engine:
        power: int
        car: "weakref.ref[Car] | None"

        def __init__(self, power: int) -> None:
            self.power = power
            self.car = None


    class Car:
        name: str
        engine: Engine

        def __init__(self, name: str, engine: Engine) -> None:
            self.name = name
            self.engine = engine


    def owner(e: Engine) -> str:
        r = e.car
        if r is None:
            return "never had one"
        c = r()
        if c is None:
            return "gone"
        return c.name


    def assemble(e: Engine, name: str) -> Car:
        c = Car(name, e)
        e.car = weakref.ref(c)
        return c
"""


def test_a_back_reference_reads_its_owner_while_it_lives(tmp_path: Path):
    out = _same(tmp_path, OWNER + """

    def main() -> None:
        e = Engine(90)
        print(owner(e))
        c: Car | None = assemble(e, "first")
        print(owner(e))
        c = None
        print(owner(e))
        d = assemble(e, "second")
        print(owner(e), d.engine.power)
        assemble(e, "third")
        print(owner(e))
    """)
    assert out.split("\n")[:6] == ["never had one", "first", "gone", "second 90", "gone", ""]


def test_an_object_dies_at_the_moment_it_does_in_cpython(tmp_path: Path):
    """Every way a last reference goes: a name bound again, a return, a temporary, a field, a list item, an exception."""
    _same(tmp_path, """
    import weakref


    class Node:
        n: int

        def __init__(self, n: int) -> None:
            self.n = n


    class Box:
        held: Node | None

        def __init__(self, held: Node | None) -> None:
            self.held = held


    def show(what: str, r: weakref.ref[Node]) -> None:
        o = r()
        if o is None:
            print(what, "dead")
        else:
            print(what, o.n)


    def local() -> weakref.ref[Node]:
        x = Node(1)
        r = weakref.ref(x)
        show("inside", r)
        return r


    def same(x: Node) -> Node:
        return x


    def fails(keep: list[weakref.ref[Node]]) -> None:
        x = Node(7)
        keep.append(weakref.ref(x))
        raise ValueError("no")


    def main() -> None:
        show("returned", local())
        show("temporary", weakref.ref(Node(2)))
        x = Node(3)
        r = weakref.ref(x)
        y = same(x)
        x = Node(4)
        show("second name", r)
        y = x
        show("rebound", r)
        b = Box(Node(5))
        h: Node | None = b.held
        if h is not None:
            r = weakref.ref(h)
        h = None
        show("in a field", r)
        b.held = None
        show("field emptied", r)
        xs = [Node(6), Node(8)]
        r = weakref.ref(xs[0])
        show("in a list", r)
        xs.pop(0)
        show("popped", r)
        keep: list[weakref.ref[Node]] = []
        try:
            fails(keep)
        except ValueError as e:
            print(e)
        for k in keep:
            show("after the error", k)
        print(y.n, len(xs))
    """)


def test_a_strong_reference_from_a_weak_one_keeps_the_object(tmp_path: Path):
    _same(tmp_path, OWNER + """

    def main() -> None:
        e = Engine(1)
        c: Car | None = assemble(e, "kept")
        r = e.car
        if r is None:
            return
        got: Car | None = r()
        c = None
        print(owner(e))
        if got is not None:
            print(got.name, got.engine.power)
        got = None
        print(owner(e), r() is None)
    """)


def test_references_to_one_object_are_one_reference(tmp_path: Path):
    _same(tmp_path, """
    import weakref
    from weakref import ref


    class Node:
        n: int

        def __init__(self, n: int) -> None:
            self.n = n


    def main() -> None:
        x = Node(1)
        y = Node(1)
        a = weakref.ref(x)
        b = ref(x)
        c = ref(y)
        print(a is b, a is c)
        for i in range(200):        # the memory of a dead object is used again: the old reference stays dead
            x = Node(i)
            d = ref(x)
            o = d()
            print(a() is None, b() is None, o is x, d is a)
    """)


def test_a_tree_with_weak_parents_has_no_collector(tmp_path: Path):
    _same(tmp_path, """
    import weakref


    class Tree:
        name: str
        left: "Tree | None"
        right: "Tree | None"
        parent: "weakref.ref[Tree] | None"

        def __init__(self, name: str, left: "Tree | None", right: "Tree | None") -> None:
            self.name = name
            self.left = left
            self.right = right
            self.parent = None

        def path(self) -> str:
            r = self.parent
            if r is None:
                return self.name
            p = r()
            if p is None:
                return "?/" + self.name
            return p.path() + "/" + self.name

        def up(self) -> "Tree | None":
            r = self.parent
            return None if r is None else r()


    def adopt(t: Tree) -> Tree:
        a = t.left
        b = t.right
        if a is not None:
            a.parent = weakref.ref(t)
        if b is not None:
            b.parent = weakref.ref(t)
        return t


    def build(name: str, depth: int) -> Tree:
        if depth == 0:
            return Tree(name, None, None)
        return adopt(Tree(name, build(name + "l", depth - 1), build(name + "r", depth - 1)))


    def first_leaf(t: Tree) -> Tree:
        while True:
            a = t.left
            if a is None:
                return t
            t = a


    def main() -> None:
        t: Tree | None = build("t", 3)
        if t is None:
            return
        low = first_leaf(t)
        print(low.path())
        keep: Tree | None = low.up()
        t = None
        print(low.path(), keep is None)
        keep = None
        print(low.path())
    """)


def test_references_in_containers_arguments_and_returns(tmp_path: Path):
    _same(tmp_path, """
    import weakref


    class Topic:
        name: str
        readers: "list[weakref.ref[Reader]]"

        def __init__(self, name: str) -> None:
            self.name = name
            self.readers = []

        def add(self, r: "Reader") -> "weakref.ref[Reader]":
            w = weakref.ref(r)
            self.readers.append(w)
            return w

        def send(self, text: str) -> int:
            n = 0
            for w in self.readers:
                r = w()
                if r is not None:
                    r.take(self.name + ": " + text)
                    n += 1
            return n


    class Reader:
        name: str
        got: list[str]

        def __init__(self, name: str) -> None:
            self.name = name
            self.got = []

        def take(self, text: str) -> None:
            self.got.append(text)
            print(self.name, text, len(self.got))

        def me(self) -> "weakref.ref[Reader]":
            return weakref.ref(self)


    def visit(t: Topic) -> None:
        guest = Reader("guest")
        w = t.add(guest)
        print(w is guest.me(), w is t.readers[len(t.readers) - 1])
        print(t.send("hello"))


    def main() -> None:
        t = Topic("news")
        a = Reader("a")
        t.add(a)
        visit(t)
        print(t.send("bye"))
        o = t.readers[1]()
        print(o is None, len(a.got))
    """)


def test_a_finalizer_sees_its_dying_owner_as_dead(tmp_path: Path):
    """The owner's references are cleared before its fields are released, so the part's `__del__` finds nothing."""
    out = _same(tmp_path, """
    import weakref


    class Part:
        name: str
        owner: "weakref.ref[Whole] | None"

        def __init__(self, name: str, owner: "weakref.ref[Whole] | None") -> None:
            self.name = name
            self.owner = owner

        def __del__(self) -> None:
            r = self.owner
            if r is None:
                print("del", self.name, "alone")
            elif r() is None:
                print("del", self.name, "owner gone")
            else:
                print("del", self.name, "owner there")


    class Whole:
        part: Part

        def __init__(self, part: Part) -> None:
            self.part = part


    def main() -> None:
        w: Whole | None = Whole(Part("a", None))
        if w is not None:
            r = weakref.ref(w)
            w.part = Part("b", r)
            w.part = Part("c", r)
        w = None
        print("end")
    """)
    assert out == "del a alone\ndel b owner there\ndel c owner gone\nend\n"


def test_a_class_with_a_finalizer_is_alive_in_it_and_dead_after(tmp_path: Path):
    _same(tmp_path, """
    import weakref


    class Res:
        n: int

        def __init__(self, n: int) -> None:
            self.n = n

        def __del__(self) -> None:
            print("del", self.n)


    def main() -> None:
        x: Res | None = Res(1)
        if x is not None:
            r = weakref.ref(x)
            print(r() is None)
            x = None
            print(r() is None)
    """)


NODE = """
    import threading
    import weakref


    class Node:
        n: int
        to: "Node | None"

        def __init__(self, n: int) -> None:
            self.n = n
            self.to = None
"""


@pytest.mark.parametrize("body, rule, words", [
    ("r = weakref.ref(Node(1), print)", "aot/weakref", "callback"),
    ("r = weakref.proxy(Node(1))", "aot/weakref", "weakref.proxy"),
    ("r = weakref.ref(3)", "aot/weakref", "class of the program"),
    ("a = weakref.ref(Node(1))\n        b = a\n        print(a == b)", "aot/weakref", "`is`"),
    ("a = Node(1)\n        b = Node(2)\n        a.to = b\n        b.to = a\n        r = weakref.ref(a)\n        print(r() is None)",
     "aot/weak-cycle", "Node.to"),
])
def test_what_is_refused_says_why(tmp_path: Path, body: str, rule: str, words: str):
    with pytest.raises(aot.AotError) as e:
        aot.generate(_source(tmp_path, NODE.replace("import threading\n    ", "") + f"\n\n    def main() -> None:\n        {body}\n"))
    assert rule in str(e.value) and words in str(e.value)
    assert "_tpw_" not in str(e.value)


def test_a_finalizer_cannot_bring_its_object_back_through_a_weak_reference(tmp_path: Path):
    with pytest.raises(aot.AotError) as e:
        aot.generate(_source(tmp_path, """
        import weakref


        class Keep:
            x: "Res | None"

            def __init__(self) -> None:
                self.x = None


        class Res:
            me: "weakref.ref[Res] | None"
            keep: Keep

            def __init__(self, me: "weakref.ref[Res] | None", keep: Keep) -> None:
                self.me = me
                self.keep = keep

            def __del__(self) -> None:
                r = self.me
                if r is not None:
                    o = r()
                    if o is not None:
                        print("still here")


        def main() -> None:
            a = Res(None, Keep())
            a.me = weakref.ref(a)
        """))
    assert "aot/del-resurrect" in str(e.value)


def test_an_object_shared_between_threads_has_no_weak_reference_yet(tmp_path: Path):
    with pytest.raises(aot.AotError) as e:
        aot.generate(_source(tmp_path, """
        import threading
        import weakref


        class Node:
            n: int

            def __init__(self, n: int) -> None:
                self.n = n


        def work(x: Node) -> None:
            x.n = 2


        def main() -> None:
            x = Node(1)
            r = weakref.ref(x)
            t = threading.Thread(target=work, args=(x,))
            t.start()
            t.join()
            print(r() is None)
        """))
    assert "aot/thread-share" in str(e.value) and "weak" in str(e.value)


def test_several_modules(tmp_path: Path):
    (tmp_path / "tree.py").write_text(textwrap.dedent("""
        import weakref


        class Leaf:
            up: "weakref.ref[Root] | None"

            def __init__(self) -> None:
                self.up = None


        class Root:
            name: str
            leaf: Leaf

            def __init__(self, name: str, leaf: Leaf) -> None:
                self.name = name
                self.leaf = leaf
    """).lstrip())
    _same(tmp_path, """
    import weakref

    import tree


    def main() -> None:
        leaf = tree.Leaf()
        r = tree.Root("r", leaf)
        leaf.up = weakref.ref(r)
        w = leaf.up
        o = w()
        if o is not None:
            print(o.name)
    """)


def test_the_check_command_accepts_what_a_build_does(tmp_path: Path):
    from typedpython import aotcheck

    report = aotcheck.check(_source(tmp_path, OWNER + """

    def main() -> None:
        e = Engine(90)
        c = assemble(e, "first")
        print(owner(e), c.name)
    """))
    assert report.findings == []
    assert {f.name for f in report.functions} >= {"Engine", "Car", "owner", "assemble", "main"}
    assert all(f.ready for f in report.functions) and not any("_tpw_" in f.name for f in report.functions)


def test_the_check_command_refuses_what_a_build_does(tmp_path: Path):
    from typedpython import aotcheck

    report = aotcheck.check(_source(tmp_path, NODE.replace("import threading\n    ", "") + """

    def main() -> None:
        r = weakref.ref(Node(1), print)
    """), front_end=False)
    assert [(f.rule, "callback" in f.message) for f in report.findings] == [("aot/weakref", True)]


INHERITED = """
    import weakref
    class Base:
        n: int
        up: "weakref.ref[Base] | None"
        def __init__(self, n: int) -> None:
            self.n = n
            self.up = None
        def name(self) -> str:
            return "base" + str(self.n)
    class Sub(Base):
        def name(self) -> str:
            return "sub" + str(self.n)
    def main() -> None:
        a = Sub(1)
        b = Base(2)
        b.up = weakref.ref(a)
        r = b.up
        if r is not None:
            o = r()
            if o is not None:
                print(o.name())
        w = weakref.ref(a)
        q = w()
        print(q is a)
"""


def test_a_reference_to_a_base_class_gives_the_object_of_the_subclass(tmp_path: Path):
    from typedpython import aotcheck

    assert _same(tmp_path, INHERITED) == "sub1\nTrue\n"
    report = aotcheck.check(tmp_path / "prog.py")
    assert report.findings == [] and all(f.ready for f in report.functions)
