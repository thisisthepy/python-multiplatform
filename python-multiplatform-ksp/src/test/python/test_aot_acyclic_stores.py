"""#735, design 6.3.6: a program whose every store is shown not to close a cycle has no collector, and a program that makes a cycle is
never shown to have none. Red before: every class that refers to itself by a field that changes counted as cyclic-capable.

`PROGRAMS`: name -> (shown?, source). Those with False make a cycle for an instant or for good, or look as if they could (`rotate`,
`reverse`): the analysis says so and the collector stays."""
from __future__ import annotations

import gc
import subprocess
import sys
from pathlib import Path

import pytest

from typedpython import aot
from typedpython.aot import acyclic

NODE = '''class Node:
    v: int
    next: "Node | None"
    def __init__(self, v: int, next: "Node | None") -> None:
        self.v = v
        self.next = next
'''
TREE = '''import weakref
class T:
    v: int
    kids: "list[T]"
    up: "weakref.ref[T] | None"
    def __init__(self, v: int) -> None:
        self.v = v
        self.kids = []
        self.up = None
    def add(self, c: "T") -> None:
        c.up = weakref.ref(self)
        self.kids.append(c)
    def depth(self) -> int:
        r = self.up
        if r is None:
            return 0
        p = r()
        return 0 if p is None else 1 + p.depth()
'''
BST = '''class B:
    v: int
    left: "B | None"
    right: "B | None"
    def __init__(self, v: int) -> None:
        self.v = v
        self.left = None
        self.right = None
'''
PROGRAMS = {
    "push front": (True, NODE + '''def main() -> None:
    h: Node | None = None
    for i in range(3):
        n = Node(i, None)
        n.next = h
        h = n
'''),
    "append at tail": (True, NODE + '''class L:
    head: Node | None
    tail: Node | None
    def __init__(self) -> None:
        self.head = None
        self.tail = None
    def add(self, v: int) -> None:
        n = Node(v, None)
        t = self.tail
        if t is None:
            self.head = n
        else:
            t.next = n
        self.tail = n
def main() -> None:
    l = L()
    for i in range(3):
        l.add(i)
'''),
    "remove next": (True, NODE + '''def main() -> None:
    a = Node(1, Node(2, Node(3, None)))
    b = a.next
    if b is not None:
        a.next = b.next
'''),
    "insert after": (True, NODE + '''def main() -> None:
    a = Node(1, Node(2, None))
    n = Node(3, None)
    n.next = a.next
    a.next = n
    a.next = Node(4, a.next)
'''),
    "self": (False, NODE + '''def main() -> None:
    a = Node(1, None)
    a.next = a
'''),
    "alias": (False, NODE + '''def main() -> None:
    a = Node(1, None)
    b = a
    c = Node(2, b)
    a.next = c
'''),
    "fresh then parent": (False, NODE + '''def main() -> None:
    a = Node(1, None)
    n = Node(2, None)
    n.next = a
    a.next = n
'''),
    "through a call": (False, NODE + '''def link(a: Node, b: Node) -> None:
    a.next = b
def main() -> None:
    a = Node(1, None)
    b = Node(2, None)
    link(a, b)
    link(b, a)
'''),
    "call apart": (True, NODE + '''def link(a: Node, b: Node) -> None:
    a.next = b
def main() -> None:
    a = Node(1, None)
    b = Node(2, None)
    link(a, b)
    link(b, Node(3, None))
'''),
    "reverse": (False, NODE + '''def rev(g: Node | None) -> Node | None:
    p: Node | None = None
    h: Node | None = g
    while h is not None:
        n = h.next
        h.next = p
        p = h
        h = n
    return p
def main() -> None:
    rev(Node(1, Node(2, None)))
'''),
    "tree add": (True, TREE + '''def main() -> None:
    r = T(0)
    for i in range(3):
        c = T(i)
        c.add(T(7))
        r.add(c)
    print(len(r.kids))
    k = r.kids[0]
    print(k.depth(), len(k.kids))
    for c in r.kids:
        for g in c.kids:
            print(g.depth())
'''),
    "tree parse": (True, TREE + '''def parse(d: int) -> T:
    t = T(d)
    while len(t.kids) < d:
        t.add(parse(d - 1))
    return t
def main() -> None:
    t = parse(3)
    t.add(parse(2))
    print(t.depth(), len(t.kids))
'''),
    "tree add parent": (False, TREE + '''def main() -> None:
    r = T(0)
    c = T(1)
    r.add(c)
    c.add(r)
'''),
    "tree through weak": (False, TREE + '''def main() -> None:
    r = T(0)
    c = T(1)
    r.add(c)
    u = c.up
    if u is not None:
        p = u()
        if p is not None:
            c.kids.append(p)
'''),
    "tree walk stack": (True, TREE + '''def main() -> None:
    r = T(0)
    r.add(T(1))
    todo = [r]
    n = 0
    while len(todo) > 0:
        t = todo.pop()
        n += t.v
        for k in t.kids:
            todo.append(k)
    print(n)
'''),
    "collect list": (True, TREE + '''def leaves(t: T, out: list[T]) -> None:
    if len(t.kids) == 0:
        out.append(t)
    for k in t.kids:
        leaves(k, out)
def main() -> None:
    r = T(0)
    r.add(T(1))
    out: list[T] = []
    leaves(r, out)
    print(len(out))
'''),
    "bst insert": (True, BST + '''def insert(t: B | None, v: int) -> B:
    if t is None:
        return B(v)
    if v < t.v:
        t.left = insert(t.left, v)
    else:
        t.right = insert(t.right, v)
    return t
def main() -> None:
    r: B | None = None
    for i in range(5):
        r = insert(r, i * 3 % 5)
'''),
    "bst loop": (True, BST + '''def insert(root: B, v: int) -> None:
    t = root
    while True:
        if v < t.v:
            l = t.left
            if l is None:
                t.left = B(v)
                return
            t = l
        else:
            r = t.right
            if r is None:
                t.right = B(v)
                return
            t = r
def main() -> None:
    r = B(3)
    for i in range(5):
        insert(r, i)
'''),
    "bst delete": (True, BST + '''def low(t: B) -> int:
    l = t.left
    if l is None:
        return t.v
    return low(l)
def delete(t: B | None, v: int) -> B | None:
    if t is None:
        return None
    if v < t.v:
        t.left = delete(t.left, v)
    elif v > t.v:
        t.right = delete(t.right, v)
    else:
        if t.left is None:
            return t.right
        r = t.right
        if r is None:
            return t.left
        t.v = low(r)
        t.right = delete(t.right, t.v)
    return t
def main() -> None:
    b = B(3)
    b.left = B(1)
    b.right = B(4)
    delete(b, 3)
'''),
    "rotate": (False, BST + '''def rot(t: B) -> B:
    l = t.left
    if l is None:
        return t
    t.left = l.right
    l.right = t
    return l
def main() -> None:
    b = B(3)
    b.left = B(1)
    rot(b)
'''),
    "trie": (True, '''class N:
    kids: "dict[str, N]"
    end: bool
    def __init__(self) -> None:
        self.kids = {}
        self.end = False
def put(root: N, w: str) -> None:
    n = root
    for c in w:
        if c not in n.kids:
            n.kids[c] = N()
        n = n.kids[c]
    n.end = True
def main() -> None:
    r = N()
    put(r, "abc")
    put(r, "abd")
'''),
    "graph": (False, '''class G:
    to: "list[G]"
    def __init__(self) -> None:
        self.to = []
def main() -> None:
    xs: list[G] = [G() for i in range(3)]
    for i in range(3):
        x: G = xs[i]
        x.to.append(xs[(i + 1) % 3])
'''),
    "handler": (False, NODE + '''def f(a: Node, b: Node, n: int) -> None:
    b.next = a
    if n > 0:
        raise ValueError("x")
    b.next = None
def main() -> None:
    a = Node(1, None)
    b = Node(2, None)
    try:
        f(a, b, 1)
    except ValueError:
        a.next = b
'''),
    "weak only then tie": (False, "import weakref\n" + BST.replace("    def __init__","    up: \"weakref.ref[B] | None\"\n    def __init__") + '''        self.up = None
def tie(p: B) -> None:
    r = p.up
    if r is not None:
        o = r()
        if o is not None:
            o.right = p
def main() -> None:
    x = B(0)
    a = B(1)
    c = B(2)
    a.left = x
    c.left = x
    c.up = weakref.ref(a)
    tie(c)
    c.right = a
'''),
    "thread own list": (True, "import threading\n" + NODE + '''def work(n: int) -> None:
    h: Node | None = None
    for i in range(n):
        m = Node(i, None)
        m.next = h
        h = m
def main() -> None:
    t = threading.Thread(target=work, args=(3,))
    t.start()
    t.join()
'''),
    "thread given a list": (True, "import threading\n" + NODE + '''def work(n: Node) -> None:
    n.next = Node(5, None)
def main() -> None:
    a = Node(1, None)
    t = threading.Thread(target=work, args=(a,))
    t.start()
    t.join()
    print(a.v)
'''),
    "thread links two": (False, "import threading\n" + NODE + '''def work(a: Node, b: Node) -> None:
    a.next = b
def main() -> None:
    a = Node(1, None)
    b = Node(2, None)
    t = threading.Thread(target=work, args=(a, b))
    t.start()
    t.join()
    b.next = a
'''),
    "queue hands over": (False, "import queue\n" + NODE + '''def main() -> None:
    q: queue.Queue[Node] = queue.Queue()
    a = Node(1, None)
    q.put(a)
    b = q.get()
    a.next = b
'''),
}
MAIN = 'if __name__ == "__main__":\n    main()\n'
HARMLESS = {"rotate", "reverse", "fresh then parent", "handler"}        # a cycle for an instant, or none this time


def _verdict(tmp_path: Path, src: str, monkeypatch) -> tuple[bool, str]:
    """(every group is shown, the C or the refusal)."""
    seen = []
    read = acyclic.analyze
    monkeypatch.setattr(acyclic, "analyze", lambda *a: seen.append(read(*a)) or seen[-1])
    p = tmp_path / "prog.py"
    p.write_text(src + MAIN)
    try:
        text = aot.generate(p)
    except aot.AotError as e:
        text = str(e)
    assert seen and seen[0].unknown is None, seen
    return not seen[0].why, text


@pytest.mark.parametrize("name", [n for n, (shown, _) in PROGRAMS.items() if shown])
def test_a_program_that_closes_no_cycle_has_no_collector(tmp_path: Path, name: str, monkeypatch):
    src = PROGRAMS[name][1]
    shown, c = _verdict(tmp_path, src, monkeypatch)
    assert shown and "tpa_gc_" not in c and "error" not in c.split("\n")[0]
    exe = aot.build(tmp_path / "prog.py", tmp_path / "bin")
    want = subprocess.run([sys.executable, str(tmp_path / "prog.py")], capture_output=True, text=True, check=True).stdout
    got = subprocess.run([str(exe)], capture_output=True, text=True)
    assert (got.returncode, got.stdout, got.stderr) == (0, want, "")


@pytest.mark.collector
@pytest.mark.parametrize("name", [n for n, (shown, _) in PROGRAMS.items() if not shown])
def test_a_program_that_may_close_a_cycle_is_not_shown(tmp_path: Path, name: str, monkeypatch):
    shown, text = _verdict(tmp_path, PROGRAMS[name][1], monkeypatch)
    assert not shown
    assert "tpa_gc_track" in text or "aot/weak-cycle" in text or "aot/thread-cycle" in text


@pytest.mark.parametrize("name", list(PROGRAMS))
def test_the_verdicts_agree_with_the_cycles_cpython_finds(name: str):
    """The table itself: CPython's collector finds nothing after a program marked True, and finds a cycle where one stays."""
    shown, src = PROGRAMS[name]
    space: dict[str, object] = {"__name__": "prog"}
    exec(src, space)
    gc.collect()
    gc.disable()
    try:
        space["main"]()                                         # type: ignore[operator]
        gc.set_debug(gc.DEBUG_SAVEALL)
        gc.collect()
        mine = [o for o in gc.garbage if type(o).__module__ == "prog"]
    finally:
        gc.set_debug(0)
        gc.garbage.clear()
        gc.enable()
    if shown:
        assert mine == []
    elif name not in HARMLESS:
        assert mine


BACK = '''import queue
import threading


class N:
    a: "N | None"

    def __init__(self, a: "N | None") -> None:
        self.a = a


class H:
    n: "N | None"

    def __init__(self) -> None:
        self.n = None


def work(p: N, qu: queue.Queue[N], xs: list[N], h: H) -> None:
    {work}


def main() -> None:
    h = H()
    xs: list[N] = []
    qu: queue.Queue[N] = queue.Queue()
    x = N(None)
    t = threading.Thread(target=work, args=(x, qu, xs, h))
    t.start()
    t.join()
    y = {read}
    if y is not None:
        {tie}


if __name__ == "__main__":
    main()
'''


@pytest.mark.parametrize("work, read, tie", [
    ("qu.put(N(p))", "qu.get()", "x.a = y"),
    ("xs.append(N(p))", "xs[0]", "x.a = y"),
    ("h.n = N(p)", "h.n", "x.a = y"),
    ("qu.put(p)", "qu.get()", "x.a = y"),
    ("xs.append(p)", "xs[0]", "x.a = y"),
    ("p.a = N(None)\n    qu.put(p)", "qu.get().a", "y.a = x"),
])
def test_what_comes_back_from_a_thread_may_lead_to_what_was_given(tmp_path: Path, work: str, read: str, tie: str):
    """Each closes a cycle in CPython: an object another thread could reach is tied to one that came from there."""
    p = tmp_path / "prog.py"
    p.write_text(BACK.format(work=work, read=read, tie=tie), encoding="utf-8")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(p)
    assert {f.rule for f in raised.value.findings} == {"aot/thread-cycle"}
