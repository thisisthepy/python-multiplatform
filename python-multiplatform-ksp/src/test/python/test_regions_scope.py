"""TypedPython scope-bump regions (SPEC N-12c step 1, #440).

N-12b hosts only allowed `check(make(d))` in one statement. Step 1 widens the host form to a local:
`t = make(d); ... check(t)`. The local's region is owned by the host: it is reset at each assignment of
the local (a loop rewinds it per iteration and grows its chunks once) and freed in the common exit block
on every edge (normal return, return mid-scope, exception, deopt). Design:
docs/design/typedpython-regions.md section 9.

Proof rule (verifier, recomputed, never trusted): a host's OBJ local is a region local only when every
assignment to it is an `Assign` of a producer `Call` (one class), every read of it is the region argument
of a consumer call after a definite assignment, and the host holds no snapshot, continuation or virtual
object. Anything else (returned, stored, passed to a non-consumer, reassigned from a non-producer, read
where it may be unbound) leaves the function a normal compiled function with real objects.
"""
from __future__ import annotations

import gc
import sys
import textwrap
import types

import pytest

from test_cgen import runtime_dir, need_runtime
from typedpython import cbuild, cgen, cost, frontend, verify

SOURCE = textwrap.dedent('''\
    """typedpython scope region test module."""


    @compiled
    class Node:
        __slots__ = ("left", "right")
        left: "Node | None"
        right: "Node | None"

        def __init__(self, left: "Node | None", right: "Node | None") -> None:
            self.left = left
            self.right = right


    @compiled
    def make(depth: int) -> Node:
        if depth > 0:
            return Node(make(depth - 1), make(depth - 1))
        return Node(None, None)


    @compiled
    def check(node: Node) -> int:
        left: Node | None = node.left
        right: Node | None = node.right
        if left is None or right is None:
            return 1
        return 1 + check(left) + check(right)


    @compiled
    def local_sum(d: int) -> int:
        t = make(d)
        return check(t)


    @compiled
    def local_twice(d: int) -> int:
        t = make(d)
        a: int = check(t)
        b: int = check(t)
        return a + b


    @compiled
    def local_mid(d: int, k: int) -> int:
        t = make(d)
        if k > 0:
            return check(t)
        return check(t) * 2


    @compiled
    def local_div(d: int, k: int) -> int:
        t = make(d)
        x: int = 10 // k
        return check(t) + x


    @compiled
    def local_loop(d: int, n: int) -> int:
        acc: int = 0
        for i in range(n):
            t = make(d)
            if i % 3 == 1:
                continue
            acc += check(t)
            if i == 8:
                break
        return acc


    @compiled
    def peek(node: Node, other: Node) -> int:
        if node is other:
            return 1
        return 0


    @compiled
    def ret_local(d: int) -> Node:
        t = make(d)
        return t


    @compiled
    def stored(d: int) -> int:
        t = make(d)
        xs = [t]
        return check(t) + len(xs)


    @compiled
    def passed(d: int) -> int:
        t = make(d)
        return check(t) + peek(t, t)


    @compiled
    def renewed(d: int) -> int:
        t = make(d)
        if d > 100:
            t = Node(None, None)
        return check(t)


    @compiled
    def after_loop(d: int, n: int) -> int:
        for i in range(n):
            t = make(d)
        return check(t)


    @compiled
    def alias(d: int) -> int:
        t = make(d)
        u = t
        return check(u)


    @compiled
    def aliased(d: int) -> int:
        t = make(d)
        if t is None:
            return 0
        return check(t)
''')

HOSTS = ("local_sum", "local_twice", "local_mid", "local_div", "local_loop")
NOT_HOSTS = ("ret_local", "passed", "renewed", "alias", "aliased")
# Refused before the region rule: the front end does not lower a list display (`stored`), and the
# verifier drops a function that may read an unbound local (`after_loop`); both stay interpreted.
NOT_COMPILED = ("stored", "after_loop")


def nodes(d: int) -> int:
    return 2 ** (d + 1) - 1


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    need_runtime()
    d = tmp_path_factory.mktemp("regscope")
    path = d / "regscope.py"
    path.write_text(SOURCE)
    proved, diags = verify.verify(frontend.lower(path))
    proved, diags = cost.apply(proved, diags)
    text = cgen.generate(proved, path, path.name)
    so = cbuild.build(text, "regscope", d / "out", runtime_dir=runtime_dir())
    ref = types.ModuleType("regscoperef")
    exec(compile(SOURCE, "regscoperef", "exec"), ref.__dict__)
    return types.SimpleNamespace(path=path, proved=proved, text=text, ref=ref,
                                 m=cbuild.load("regscope", so),
                                 fns={f.name: f for f in proved.functions})


def regions(fns, name):
    return tuple(fns[name].regions) if name in fns else ()


# --- the proof ------------------------------------------------------------------------------------------

def test_the_local_form_is_a_host(built):
    for name in HOSTS:
        assert regions(built.fns, name) == ("make",), name


def test_the_negative_locals_are_not_hosts(built):
    for name in NOT_HOSTS:
        assert name in built.fns and regions(built.fns, name) == (), name
    for name in NOT_COMPILED:
        assert name not in built.fns, name


def test_mutation_disabling_the_region_local_rule_turns_negatives_into_hosts(built, monkeypatch):
    """`_RegionScan.lfail` refuses a local that is assigned from anything but a producer call (a `New`,
    another local) or read where it may be unbound. Disabled, `renewed` (a real node assigned to the
    local) becomes a host, which would put a real node's fields into a region pointer: the negative test
    above is what catches it."""
    monkeypatch.setattr(verify._RegionScan, "lfail", lambda self: None)
    mutated, _ = verify.verify(frontend.lower(built.path))
    got = {f.name: tuple(f.regions) for f in mutated.functions}
    assert got.get("renewed") == ("make",), got.get("renewed")


# --- runtime: counters, results, every exit edge --------------------------------------------------------

def test_one_region_per_call(built):
    stats = built.m.__typedpython_region_stats__
    for name, want in (("local_sum", nodes(6)), ("local_twice", 2 * nodes(6))):
        o0, f0, n0 = stats()
        assert getattr(built.m, name)(6) == want
        o1, f1, n1 = stats()
        assert (o1 - o0, f1 - f0, n1 - n0) == (1, 1, nodes(6)), name


def test_results_equal_the_interpreter(built):
    for d in (0, 1, 4, 9):
        assert built.m.local_sum(d) == built.ref.local_sum(d)
        assert built.m.local_twice(d) == built.ref.local_twice(d)
        for k in (-1, 0, 1):
            assert built.m.local_mid(d, k) == built.ref.local_mid(d, k)
        assert built.m.local_div(d, 3) == built.ref.local_div(d, 3)
        for n in (0, 1, 2, 5, 8, 20):
            assert built.m.local_loop(d, n) == built.ref.local_loop(d, n)
    assert built.m.renewed(3) == built.ref.renewed(3)
    assert built.m.passed(3) == built.ref.passed(3) == nodes(3) + 1
    assert built.m.alias(3) == built.ref.alias(3)
    assert built.m.after_loop(3, 2) == built.ref.after_loop(3, 2)
    with pytest.raises(UnboundLocalError):
        built.m.after_loop(3, 0)
    t = built.m.ret_local(3)
    assert type(t) is built.m.Node and built.m.check(t) == nodes(3)


def test_return_mid_scope_frees(built):
    stats, chunks = built.m.__typedpython_region_stats__, built.m.__typedpython_region_chunks__
    for k in (1, 0):
        a0, c0 = chunks()
        o0, f0, _ = stats()
        built.m.local_mid(9, k)
        o1, f1, _ = stats()
        a1, c1 = chunks()
        assert (o1 - o0, f1 - f0) == (1, 1) and a1 - a0 == c1 - c0 >= 1, k


def test_an_exception_between_make_and_check_frees(built):
    stats, chunks = built.m.__typedpython_region_stats__, built.m.__typedpython_region_chunks__
    a0, c0 = chunks()
    o0, f0, _ = stats()
    with pytest.raises(ZeroDivisionError):
        built.m.local_div(9, 0)
    with pytest.raises(ZeroDivisionError):
        built.ref.local_div(9, 0)
    o1, f1, _ = stats()
    a1, c1 = chunks()
    assert o1 - o0 == f1 - f0 and a1 - a0 == c1 - c0


def test_a_deopt_after_the_tree_is_built_redoes_and_frees(built):
    m = built.m
    stats, chunks = m.__typedpython_region_stats__, m.__typedpython_region_chunks__
    d0 = m.__typedpython_deopts__
    a0, c0 = chunks()
    o0, f0, _ = stats()
    m.__typedpython_region_fail_after__(40)
    try:
        assert m.local_twice(6) == 2 * nodes(6)
    finally:
        m.__typedpython_region_fail_after__(-1)
    o1, f1, _ = stats()
    a1, c1 = chunks()
    assert m.__typedpython_deopts__ >= d0 + 1
    assert o1 - o0 == f1 - f0 and a1 - a0 == c1 - c0


def test_a_loop_resets_per_iteration_and_grows_once(built):
    m = built.m
    stats, chunks = m.__typedpython_region_stats__, m.__typedpython_region_chunks__
    a0, c0 = chunks()
    o0, f0, n0 = stats()
    assert m.local_loop(5, 20) == built.ref.local_loop(5, 20)
    o1, f1, n1 = stats()
    a1, c1 = chunks()
    assert (o1 - o0, f1 - f0, n1 - n0) == (9, 9, 9 * nodes(5))     # break at i == 8; continue resets too
    assert (a1 - a0, c1 - c0) == (1, 1)                              # one 4 KiB chunk, reused, freed once


# --- differential observations: refcounts and referrers ------------------------------------------------

@pytest.mark.parametrize("name", ["local_sum", "local_loop"])
def test_refcounts_and_referrers_are_unchanged_by_a_host_call(built, name):
    m = built.m
    fn = getattr(m, name)
    args = (6,) if name == "local_sum" else (4, 10)
    fn(*args)
    gc.collect()
    watched = (m.Node, m.make, m.check, fn, None)
    r0 = [sys.getrefcount(x) for x in watched]
    g0 = [len(gc.get_referrers(x)) for x in (m.Node, m.make, m.check)]
    for _ in range(5):
        fn(*args)
    gc.collect()
    assert [sys.getrefcount(x) for x in watched][:4] == r0[:4]
    assert [len(gc.get_referrers(x)) for x in (m.Node, m.make, m.check)] == g0
    assert not [o for o in gc.get_objects() if type(o) is m.Node]


def test_the_generated_host_holds_a_region_pointer_local(built):
    text = built.text
    head = text.index("static int tp_impl_local_sum(", text.index("static int tp_impl_local_sum(") + 1)
    body = text[head:text.index("\n}\n", head)]
    assert "tp_rptr l_t = NULL;" in body and "tp_region tp_rgl0" in body
    assert "tp_region_free(&tp_rgl0);" in body and "tp_release(&l_t)" not in body
