"""TypedPython compact region layout (SPEC N-12c step 3, #440).

A link between two nodes of one region is a 4-byte self-relative offset (in 4-byte units, 0 = None)
instead of an 8-byte pointer; a bool field is 1 byte; i64 / f64 are 8 bytes with natural alignment.
Every link write is checked against the extent a 32-bit offset can reach; a link that does not fit is
a deopt (the region is freed and the call is redone interpreted, like an allocation failure), so Python
behaviour never changes. Design: docs/design/typedpython-regions.md, section "Compact layout".

Red record: written before the implementation (the bytes / extent hooks did not exist).
"""
from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

from test_cgen import runtime_dir, need_runtime
from test_regions import SCALAR_SOURCE, SOURCE, _scalar_module, nodes
from test_regions_dest import VSOURCE, _build
from typedpython import cbuild, cgen, verify

BYTES = "__typedpython_region_bytes__"      # () -> bytes of region nodes used by ended statements
EXTENT = "__typedpython_region_extent__"    # (n) -> largest |link offset| in 4-byte units; -1 default


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("rcompact"), "rcompact", SOURCE)


@pytest.fixture(scope="module")
def vbuilt(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("rcompactv"), "rcompactv", VSOURCE)


@pytest.fixture(scope="module")
def scalar(tmp_path_factory):
    need_runtime()
    d = tmp_path_factory.mktemp("rcompacts")
    path = d / "tp_region_scalar.py"
    path.write_text(SCALAR_SOURCE)
    proved, diags = verify.verify(_scalar_module())
    assert not diags, diags
    text = cgen.generate(proved, path, path.name)
    so = cbuild.build(text, "tp_region_scalar", d / "out", runtime_dir=runtime_dir())
    return cbuild.load("tp_region_scalar", so)


def _bytes_per_node(m, run, count):
    b0 = getattr(m, BYTES)()
    _, _, k0 = m.__typedpython_region_stats__()
    run()
    b1 = getattr(m, BYTES)()
    _, _, k1 = m.__typedpython_region_stats__()
    assert k1 - k0 == count
    return (b1 - b0) / count


@pytest.mark.parametrize("d", [0, 3, 10])
def test_a_two_link_node_is_eight_bytes(built, d):
    assert _bytes_per_node(built.m, lambda: built.m.tree_sum(d), nodes(d)) == 8      # was 16


def test_a_mixed_node_packs_its_fields(scalar):
    # Cell(val: i64, w: f64, ok: bool, next: link): 8 + 8 + 4 + 1 = 21, aligned to 8 -> 24 (was 32)
    assert _bytes_per_node(scalar, lambda: scalar.chain_total(9, 3), 10) == 24


@pytest.mark.parametrize("d", [0, 1, 2, 5, 9, 12])
def test_results_equal_the_interpreter(built, vbuilt, d):
    assert built.m.tree_sum(d) == built.ref.tree_sum(d) == nodes(d)
    assert vbuilt.m.vhost(d) == vbuilt.ref.vhost(d)


@pytest.mark.parametrize("n", [0, 1, 2, 9, 40])
def test_mixed_fields_equal_the_interpreter(scalar, n):
    for big in (3, -7, 2 ** 40):
        assert scalar.chain_total(n, big) == scalar.__typedpython_interpreted__["chain_total"](n, big)


@pytest.mark.parametrize("extent", [0, 1, 2, 3, 64])
def test_an_extent_overflow_deopts_redoes_and_frees(vbuilt, extent):
    m = vbuilt.m
    d0 = m.__typedpython_deopts__
    o0, f0, _ = m.__typedpython_region_stats__()
    a0, c0 = m.__typedpython_region_chunks__()
    getattr(m, EXTENT)(extent)
    try:
        got = m.vhost(9)
    finally:
        getattr(m, EXTENT)(-1)
    o1, f1, _ = m.__typedpython_region_stats__()
    a1, c1 = m.__typedpython_region_chunks__()
    assert got == vbuilt.ref.vhost(9)
    assert m.__typedpython_deopts__ == d0 + 1                    # the link did not fit: redone interpreted
    assert (o1 - o0, f1 - f0) == (1, 1)
    assert a1 - a0 == c1 - c0                                     # every chunk freed
    d1 = m.__typedpython_deopts__
    assert m.vhost(9) == vbuilt.ref.vhost(9)                      # default extent: compiled again
    assert m.__typedpython_deopts__ == d1


@pytest.mark.parametrize("after", [1, 2, 9, 31])
def test_an_allocation_failure_still_frees(built, after):
    m = built.m
    d0 = m.__typedpython_deopts__
    o0, f0, _ = m.__typedpython_region_stats__()
    a0, c0 = m.__typedpython_region_chunks__()
    m.__typedpython_region_fail_after__(after)
    try:
        assert m.tree_sum(4) == nodes(4)
    finally:
        m.__typedpython_region_fail_after__(-1)
    o1, f1, _ = m.__typedpython_region_stats__()
    a1, c1 = m.__typedpython_region_chunks__()
    assert m.__typedpython_deopts__ == d0 + 1
    assert (o1 - o0, f1 - f0) == (1, 1)
    assert a1 - a0 == c1 - c0


def test_no_region_object_is_observable(built):
    # the hooks are the only new names: no region node reaches Python
    names = {n for n in dir(built.m) if n.startswith("__typedpython_region")}
    assert BYTES in names and EXTENT in names
    assert type(built.m.tree_sum(3)) is int


def test_mutant_without_the_extent_check_is_caught(tmp_path, monkeypatch):
    """A link store that skips the extent check never deopts on a tiny extent."""
    monkeypatch.setattr(cgen, "_rlink_store",
                        lambda dst, v: f"(*({dst}) = ({v}) ? (int32_t)(((intptr_t)({v}) - (intptr_t)({dst})) / 4) : 0, 1)")
    mut = _build(tmp_path, "rcompactmut", VSOURCE)
    d0 = mut.m.__typedpython_deopts__
    getattr(mut.m, EXTENT)(1)
    try:
        assert mut.m.vhost(6) == mut.ref.vhost(6)
    finally:
        getattr(mut.m, EXTENT)(-1)
    assert mut.m.__typedpython_deopts__ == d0                     # caught: the real store deopts here


def test_mutant_decoding_with_the_wrong_base_is_caught(tmp_path, monkeypatch):
    """A link read that decodes relative to the node start instead of the field changes the result or
    crashes (run in a child process)."""
    monkeypatch.setattr(cgen, "_rlink_load",
                        lambda p, off: f"tp_rlink_dec((const char *)({p}), *(const tp_rlink *)((const char *)({p}) + {off}))")
    mut = _build(tmp_path, "rcompactmutb", VSOURCE)
    so = next((tmp_path / "out").glob("rcompactmutb*"))
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(cgen.__file__.rsplit("/", 2)[0])!r})
        from typedpython import cbuild
        m = cbuild.load("rcompactmutb", {str(so)!r})
        print(m.vhost(7))
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert r.returncode != 0 or r.stdout.strip() != str(mut.ref.vhost(7)), r.stdout


def test_mobile_builds_reserve_a_smaller_arena():
    """iOS and Android reserve 256 MiB per region instead of the desktop 4 GiB; a build may override it."""
    h = (runtime_dir() / "tp_runtime.h").read_text()
    assert "#ifndef TP_REGION_RESERVE" in h
    assert "defined(__ANDROID__) || (defined(__APPLE__) && defined(TARGET_OS_IPHONE) && TARGET_OS_IPHONE)" in h
    assert "#define TP_REGION_RESERVE ((size_t)1 << 28)" in h


def test_a_region_outgrowing_a_small_reservation_deopts_and_frees(tmp_path):
    """With a 64 KiB reservation a 2^15-node tree (256 KiB) does not fit: the call deopts, gives the
    interpreter's result and frees everything; a small tree still runs compiled."""
    from test_regions_dest import cost, frontend
    need_runtime()
    path = tmp_path / "rsmall.py"
    path.write_text(SOURCE)
    proved, diags = verify.verify(frontend.lower(path))
    proved, diags = cost.apply(proved, diags)
    text = cgen.generate(proved, path, path.name)
    so = cbuild.build(text, "rsmall", tmp_path / "out", runtime_dir=runtime_dir(),
                      flags=list(cbuild.DEFAULT_FLAGS) + ["-DTP_REGION_RESERVE=((size_t)1<<16)"])
    m = cbuild.load("rsmall", so)
    d0 = m.__typedpython_deopts__
    a0, c0 = m.__typedpython_region_chunks__()
    assert m.tree_sum(14) == nodes(14)
    assert m.__typedpython_deopts__ == d0 + 1
    a1, c1 = m.__typedpython_region_chunks__()
    assert a1 - a0 == c1 - c0
    d1 = m.__typedpython_deopts__
    assert m.tree_sum(4) == nodes(4)
    assert m.__typedpython_deopts__ == d1
