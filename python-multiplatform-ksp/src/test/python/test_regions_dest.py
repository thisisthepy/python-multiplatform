"""TypedPython destination-passing returns of region producers (SPEC N-12c step 2, #440).

A region producer is given the slot its result is held in (the host's temporary, the parent node's field
slot, or its own caller's destination when it returns a New or a producer call) and writes the root
pointer there itself: `Node(make(d - 1), make(d - 1))` allocates the parent first and builds each child
straight into `&parent[i].p`, with no separate out temporary and copy. Argument evaluation order stays
Python's; a deopt or an exception mid-build frees the region and the call is redone interpreted.
Design: docs/design/typedpython-regions.md, section "Destination-passing returns".
"""
from __future__ import annotations

import re
import sys
import textwrap
import types

import pytest

from test_cgen import runtime_dir, need_runtime
from test_regions import SOURCE, nodes
from typedpython import cbuild, cgen, cost, frontend, verify

posix_signals = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")

# Asymmetric tree: a swapped child destination changes the result.
VSOURCE = textwrap.dedent('''\
    """typedpython destination-passing test module."""


    @compiled
    class V:
        __slots__ = ("left", "right")
        left: "V | None"
        right: "V | None"

        def __init__(self, left: "V | None", right: "V | None") -> None:
            self.left = left
            self.right = right


    @compiled
    def vmake(d: int) -> V:
        if d > 1:
            return V(vmake(d - 1), vmake(d - 2))
        return V(None, None)


    @compiled
    def vcheck(n: V) -> int:
        left: V | None = n.left
        right: V | None = n.right
        if left is None or right is None:
            return 1
        return 1 + 2 * vcheck(left) + vcheck(right)


    @compiled
    def vhost(d: int) -> int:
        return vcheck(vmake(d))
''')


def _build(tmp_path, name, source):
    need_runtime()
    path = tmp_path / f"{name}.py"
    path.write_text(source)
    proved, diags = verify.verify(frontend.lower(path))
    proved, diags = cost.apply(proved, diags)
    text = cgen.generate(proved, path, path.name)
    so = cbuild.build(text, name, tmp_path / "out", runtime_dir=runtime_dir())
    ref = types.ModuleType(name + "_ref")
    exec(compile(source, name + "_ref", "exec"), ref.__dict__)
    return types.SimpleNamespace(text=text, m=cbuild.load(name, so), ref=ref, proved=proved)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("rdest"), "rdest", SOURCE)


@pytest.fixture(scope="module")
def vbuilt(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("rdestv"), "rdestv", VSOURCE)


def _body(text: str, name: str) -> str:
    start = text.rindex(f"static int tp_rimpl_{name}(")              # the definition, not the prototype
    start = text.index("{", text.index(")", start))
    end = text.index("\n}\n", start)
    return text[start:end]


def _check_dest_shape(body: str, n_children: int) -> None:
    # SPEC N-12c step 3: a link field is a 4-byte self-relative offset, so a child is built into the
    # caller's pointer temporary and the parent stores its link right after it (checked against the extent)
    calls = re.findall(r"tp_rimpl_\w+\(tp_module, tp_ts, tp_t, tp_r[^;]*?, &(tp_\w+)\);\n"
                       r"[^\n]*if \(tp_s != 0\)[^\n]*\n[^\n]*if \(!tp_rlink_set\(\(tp_rlink \*\)\((\w+) \+ (\d+)\), (tp_\w+)\)\)",
                       body)
    child = [c for c in calls if c[0] == c[3]]
    assert len(child) >= n_children, calls                       # each child linked into its parent at once
    assert len({c[2] for c in child}) == len(child), calls       # into distinct fields


def test_make_passes_the_parent_field_slot_as_the_childs_destination(built):
    body = _body(built.text, "make")
    _check_dest_shape(body, 2)
    # the parent is allocated before its children are built
    assert body.index("tp_region_alloc") < body.index("tp_rlink_set(")


def test_a_returned_node_is_written_to_the_callers_destination(built):
    body = _body(built.text, "make")
    assert "*tp_out = " in body                                # root pointer stored straight into the dest
    assert re.search(r"\*tp_out = (tp_\w+);", body)


@pytest.mark.parametrize("d", [0, 1, 2, 3, 5, 8, 11])
def test_results_equal_the_interpreter(built, d):
    assert built.m.tree_sum(d) == built.ref.tree_sum(d) == nodes(d)
    assert built.m.repeat(d, 3) == built.ref.repeat(d, 3)


@pytest.mark.parametrize("d", [0, 1, 2, 4, 7, 9])
def test_asymmetric_results_equal_the_interpreter(vbuilt, d):
    _check_dest_shape(_body(vbuilt.text, "vmake"), 2)
    assert "vhost" in {f.name for f in vbuilt.proved.functions if f.regions}
    assert vbuilt.m.vhost(d) == vbuilt.ref.vhost(d)


def test_node_and_chunk_counts_are_unchanged(built):
    m = built.m
    for d in (4, 10):
        o0, f0, k0 = m.__typedpython_region_stats__()
        a0, c0 = m.__typedpython_region_chunks__()
        assert m.tree_sum(d) == nodes(d)
        o1, f1, k1 = m.__typedpython_region_stats__()
        a1, c1 = m.__typedpython_region_chunks__()
        assert (o1 - o0, f1 - f0, k1 - k0) == (1, 1, nodes(d))
        assert a1 - a0 == c1 - c0
        if d == 4:
            assert a1 - a0 <= 1                                   # one chunk holds a small tree


@pytest.mark.parametrize("after", [1, 2, 3, 7, 20, 62, 63])
def test_an_allocation_failure_mid_build_deopts_and_frees(built, after):
    m = built.m
    d0 = m.__typedpython_deopts__
    o0, f0, _ = m.__typedpython_region_stats__()
    a0, c0 = m.__typedpython_region_chunks__()
    m.__typedpython_region_fail_after__(after)
    try:
        assert m.tree_sum(5) == nodes(5)                          # nodes(5) == 63: the last one fails too
    finally:
        m.__typedpython_region_fail_after__(-1)
    o1, f1, _ = m.__typedpython_region_stats__()
    a1, c1 = m.__typedpython_region_chunks__()
    assert m.__typedpython_deopts__ == d0 + 1
    assert (o1 - o0, f1 - f0) == (1, 1)
    assert a1 - a0 == c1 - c0


@pytest.mark.parametrize("after", [1, 4, 9, 15])
def test_an_allocation_failure_in_the_asymmetric_tree_redoes_it(vbuilt, after):
    m = vbuilt.m
    o0, f0, _ = m.__typedpython_region_stats__()
    m.__typedpython_region_fail_after__(after)
    try:
        assert m.vhost(5) == vbuilt.ref.vhost(5)
    finally:
        m.__typedpython_region_fail_after__(-1)
    o1, f1, _ = m.__typedpython_region_stats__()
    assert (o1 - o0, f1 - f0) == (1, 1)


@posix_signals
def test_an_exception_mid_build_frees_the_region(built):
    import signal

    def boom(*_):
        raise TimeoutError("tick")

    m = built.m
    old = signal.signal(signal.SIGALRM, boom)
    seen = []
    try:
        for delay in (0.0005, 0.001, 0.002, 0.005, 0.01):
            a0, c0 = m.__typedpython_region_chunks__()
            o0, f0, k0 = m.__typedpython_region_stats__()
            try:
                with pytest.raises(TimeoutError):
                    signal.setitimer(signal.ITIMER_REAL, delay)
                    m.tree_sum(22)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            a1, c1 = m.__typedpython_region_chunks__()
            o1, f1, k1 = m.__typedpython_region_stats__()
            assert a1 - a0 == c1 - c0, delay
            assert o1 - o0 == f1 - f0, delay
            seen.append(k1 - k0)
    finally:
        signal.signal(signal.SIGALRM, old)
    assert m.tree_sum(6) == nodes(6)                              # still correct afterwards


def test_mutant_writing_the_child_to_the_wrong_slot_is_caught(tmp_path, monkeypatch):
    """A destination helper that swaps the two pointer fields of V (left and right) must change the asymmetric result."""
    orig = cgen._rdest

    def swapped(t, i):
        return orig(t, 4 - i)                                     # byte offsets 0 and 4

    monkeypatch.setattr(cgen, "_rdest", swapped)
    mut = _build(tmp_path, "rdestmut", VSOURCE)
    assert mut.m.vhost(4) != mut.ref.vhost(4)
