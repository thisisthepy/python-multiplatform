"""#587 Work 1: the real-time check of the AOT mode (red first).

`@realtime` (from typedpython; the name is the issue's example, an agent proposal, not owner-confirmed) marks a function
whose whole call tree must run without a pause the program could avoid: no heap allocation other than a scope region
or a virtual object, no cyclic-capable class, nothing that links the cycle collector, no interpreter call. A violation
is the finding `aot/realtime` at the allocation site, naming the marked function it is reached from. In CPython the
marker is the identity, so the same source runs unchanged.
"""
import textwrap
from pathlib import Path

import pytest

from typedpython import aot


def write(tmp_path: Path, src: str) -> Path:
    p = tmp_path / "rt.py"
    p.write_text(textwrap.dedent(src))
    return p


def findings(tmp_path: Path, src: str):
    with pytest.raises(aot.AotError) as e:
        aot.generate(write(tmp_path, src))
    return e.value.findings


def realtime_findings(tmp_path: Path, src: str):
    return [f for f in findings(tmp_path, src) if f.rule == "aot/realtime"]


HEAD = "from typedpython import realtime\n\n\n"
MAIN = "\n\ndef main() -> None:\n    print(step(3))\n\n\nif __name__ == \"__main__\":\n    main()\n"

ACCEPTED = HEAD + '''
class P:
    __slots__ = ("x", "v")
    x: float
    v: float

    def __init__(self, x: float, v: float) -> None:
        self.x = x
        self.v = v


@realtime
def step(n: int) -> float:
    p = P(0.0, 1.0)                 # a virtual object: never on the heap
    acc = 0.0
    for i in range(n):
        p.x = p.x + p.v * 0.001
        acc += p.x * float(i)
    return acc
''' + MAIN


def test_the_marker_is_the_identity_in_cpython():
    from typedpython import realtime

    def f(x: int) -> int:
        return x + 1

    assert realtime(f) is f


def test_a_loop_of_scalars_and_virtual_objects_is_accepted(tmp_path):
    c = aot.generate(write(tmp_path, ACCEPTED))
    assert '#include "tp_aot_gc.h"' not in c


def test_a_list_built_in_the_marked_function_is_refused_at_its_line(tmp_path):
    fs = realtime_findings(tmp_path, HEAD + '''
@realtime
def step(n: int) -> int:
    xs = [0] * n
    return len(xs)
''' + MAIN)
    assert len(fs) == 1 and fs[0].line == 7 and "`step`" in fs[0].message


def test_a_str_made_in_the_marked_function_is_refused(tmp_path):
    fs = realtime_findings(tmp_path, HEAD + '''
@realtime
def step(n: int) -> int:
    s = "x" + str(n)
    return len(s)
''' + MAIN)
    assert [f.line for f in fs] == [7]


def test_an_allocation_in_a_callee_is_refused_where_it_is(tmp_path):
    fs = realtime_findings(tmp_path, HEAD + '''
def helper(n: int) -> int:
    d: dict[int, int] = {}
    d[n] = n
    return len(d)


@realtime
def step(n: int) -> int:
    return helper(n) + 1
''' + MAIN)
    assert [f.line for f in fs] == [6, 7]           # the dict made, then the store that may grow it
    assert all("`step`" in f.message and "`helper`" in f.message for f in fs)


def test_an_escaping_object_on_the_heap_is_refused(tmp_path):
    fs = realtime_findings(tmp_path, HEAD + '''
class Q:
    __slots__ = ("x",)
    x: float

    def __init__(self, x: float) -> None:
        self.x = x


def tie(q: Q, r: Q) -> float:
    return q.x + r.x


@realtime
def step(n: int) -> float:
    q: Q = Q(1.0)
    return tie(q, q)
''' + MAIN)
    assert fs and all("`step`" in f.message for f in fs)


def test_a_cyclic_capable_class_is_refused(tmp_path):
    fs = realtime_findings(tmp_path, HEAD + '''
class Node:
    __slots__ = ("v", "nxt")
    v: int
    nxt: "Node | None"

    def __init__(self, v: int, nxt: "Node | None") -> None:
        self.v = v
        self.nxt = nxt


def link(a: Node, b: Node) -> None:
    a.nxt = b


@realtime
def step(n: int) -> int:
    a: Node = Node(n, None)
    link(a, a)
    return n
''' + MAIN)
    assert fs and any("cycle" in f.message for f in fs)


def test_the_marker_outside_the_aot_check_is_not_an_unknown_decorator(tmp_path):
    fs = findings(tmp_path, HEAD + '''
@realtime
def step(n: int) -> int:
    xs = [n]
    return len(xs)
''' + MAIN)
    assert "aot/decorator" not in {f.rule for f in fs}


def test_a_library_export_marked_realtime_is_checked(tmp_path):
    src = write(tmp_path, HEAD + '''
@realtime
def step(n: int) -> int:
    xs = [0] * n
    return len(xs)


@realtime
def fine(n: int) -> float:
    acc = 0.0
    for i in range(n):
        acc += float(i) * 0.5
    return acc
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["step", "fine"], prefix="rt")
    assert [(f.rule, f.line) for f in e.value.findings] == [("aot/realtime", 7)]
    aot.generate_library(src, exports=["fine"], prefix="rt")
