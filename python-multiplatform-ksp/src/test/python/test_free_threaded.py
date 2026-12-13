"""Compiled modules are safe on free-threaded CPython 3.15t (python-multiplatform #159, #141 phase 2).

Free-threaded 3.15t is the only build (maintainer decision 2026-10-04). A generated extension must
  * declare `Py_mod_gil = Py_MOD_GIL_NOT_USED`, so importing it does not switch the GIL back on;
  * keep its shared mutable state thread-safe (runtime/API.md "Free-threaded CPython");
  * read nothing through a borrowed reference that another thread can free;
  * hold the list's critical section from before the copy-in to after the write-back (array params);
    a pure function with three or more list parameters reads them element by element instead (#255).

Every concurrency scenario runs in a CHILD interpreter with a timeout (a crash or a deadlock fails
one test, not the run). Iteration counts scale with TP_FT_STRESS (default 1).

Red record (before the change, on the 3.15t venv): the GIL test and the three module-level checks
failed (`Py_mod_gil` absent, the GIL came back at import), the concurrent counters lost updates, and
a three-list function was compiled.

#255 (three or more lists, design/typedpython.md 4.3.6): red before the change, the pure functions with
three and seven list parameters (`three`, `seven`, `order3`, `sum3`) were not compiled, so `built` failed
and every test of this file using it errored; the front-end, verifier and cgen tests of the 3-list
section failed (verify.ARRAY_DIRECT did not exist).

#391 (stores seen by element reads that take no lock, design/typedpython.md 4.3.6 사): expected red
before the change, `test_list_stores_reach_lock_free_readers_in_program_order` (bad > 0: the write-back
stored the dirty slots in index order at the end, so a reader saw the new xs[0] of `fill_down_int` with
the old xs[-1]; a race, so it can pass by chance) and
`test_list_parameter_stores_are_written_through` (no `tp_i64_array_st` in the generated C). Not run by
the agent that wrote them (agents do not run test suites, AGENTS.md 10): CI records the result.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
import sysconfig
import textwrap
from pathlib import Path

import pytest

from conftest import COMPILED_SHIM
from typedpython import cbuild, cgen, frontend, pipeline, verify

STRESS = max(1, int(os.environ.get("TP_FT_STRESS", "1")))
FREE_THREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))

SOURCE = '''\


@compiled
def mon_probe(x: int) -> int:
    return x + 1


@compiled
class Cell:
    __slots__ = ("a", "b")
    a: object
    b: object

    def __init__(self, a: object, b: object) -> None:
        self.a = a
        self.b = b


@compiled
class Twin:
    __slots__ = ("a", "b")
    a: object
    b: object

    def __init__(self, a: object, b: object) -> None:
        self.a = a
        self.b = b


@compiled
def geta(c: Cell) -> object:
    return c.a


@compiled
def seta(c: Cell, v: object) -> None:
    c.a = v


@compiled
def mk(a: object, b: object) -> Cell:
    return Cell(a, b)


@compiled
def fresh(a: object, n: int) -> object:
    c = Cell(a, None)
    keep: object = c                    # read as a value: c is a real object, not virtual (N-12a)
    s: object = None
    for i in range(n):
        s = c.a
    return s


@compiled
def vpick(a: object, b: object) -> object:
    c = Cell(a, b)
    return c.b


@compiled
def total(xs: list[float], rounds: int) -> float:
    s: float = 0.0
    for r in range(rounds):
        for i in range(len(xs)):
            s += xs[i]
    return s


@compiled
def fill(xs: list[float], v: float) -> None:
    for i in range(len(xs)):
        xs[i] = v


@compiled
def edge(xs: list[float]) -> float:
    return xs[0] - xs[len(xs) - 1]


@compiled
def fill_int(xs: list[int], v: int) -> None:
    for i in range(len(xs)):
        xs[i] = v


@compiled
def fill_down_int(xs: list[int], v: int) -> None:
    for i in range(len(xs) - 1, -1, -1):
        xs[i] = v


@compiled
def edge_int(xs: list[int]) -> int:
    return xs[0] - xs[len(xs) - 1]


@compiled
def rotate(xs: list[float]) -> None:
    if len(xs) > 1:
        first: float = xs[0]
        for i in range(1, len(xs)):
            xs[i - 1] = xs[i]
        xs[len(xs) - 1] = first


@compiled
def zero2(xs: list[int], ys: list[int]) -> int:
    for i in range(len(xs)):
        xs[i] = 0
    for i in range(len(ys)):
        ys[i] = 0
    return 0


@compiled
def pair_edge(xs: list[int], ys: list[int]) -> int:
    return xs[0] - ys[len(ys) - 1]


@compiled
def three(a: list[int], b: list[int], c: list[int]) -> int:
    return len(a) + len(b) + len(c)


@compiled
def bump1(a: list[float]) -> None:
    for i in range(len(a)):
        a[i] = a[i] + 1.0


@compiled
def bump2(a: list[float], b: list[float]) -> None:
    for i in range(len(a)):
        a[i] = a[i] + 1.0
    for i in range(len(b)):
        b[i] = b[i] + 1.0


@compiled
def bump3(a: list[float], b: list[float], c: list[float]) -> None:
    for i in range(len(a)):
        a[i] = a[i] + 1.0
    for i in range(len(b)):
        b[i] = b[i] + 1.0
    for i in range(len(c)):
        c[i] = c[i] + 1.0


@compiled
def seven(x: list[float], y: list[float], z: list[float], vx: list[float], vy: list[float],
          vz: list[float], w: list[float]) -> float:
    e: float = 0.0
    for i in range(len(x)):
        e += 0.5 * w[i] * (vx[i] * vx[i] + vy[i] * vy[i] + vz[i] * vz[i])
        for j in range(i + 1, len(x)):
            dx: float = x[i] - x[j]
            dy: float = y[i] - y[j]
            dz: float = z[i] - z[j]
            e -= w[i] * w[j] * (dx * dx + dy * dy + dz * dz)
    return e


@compiled
def order3(a: list[float], b: list[float], c: list[float]) -> float:
    x: float = a[0]
    y: float = b[0]
    z: float = c[0]
    return z - x + 0.0 * y


@compiled
def sum3(a: list[float], b: list[float], c: list[float]) -> float:
    return a[0] + b[0] + c[0]


K: int = 3


@compiled
def three_k(a: list[int], b: list[int], c: list[int]) -> int:
    return len(a) + len(b) + len(c) + K


@compiled
def usek(x: int) -> int:
    return x + K


_hold = None
G1: int = 5


@compiled
def win1(a: list[int]) -> None:
    a[0] = G1
    a[2] = a[1]


@compiled
def win2(a: list[int], b: list[int]) -> None:
    a[0] = G1
    b[0] = a[1]


SENT = None


@compiled
def glob_win(a: list[int], o: object) -> bool:
    a[0] = 1
    return o is SENT


@compiled
def callee_eg_win(a: list[int]) -> int:
    return usek(a[0])
'''

LOADER = COMPILED_SHIM + """\
import faulthandler, importlib.machinery, importlib.util, json, sys, threading, time
faulthandler.enable()
path = sys.argv[1]
loader = importlib.machinery.ExtensionFileLoader("ftmod", path)
spec = importlib.util.spec_from_file_location("ftmod", path, loader=loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
STRESS = int(sys.argv[2])


def run_threads(targets):
    errors = []

    def wrap(fn):
        def go():
            try:
                fn()
            except BaseException as e:      # a failed assertion in a worker must reach the report
                errors.append(repr(e))
        return go

    ts = [threading.Thread(target=wrap(t)) for t in targets]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return errors
"""


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    d = tmp_path_factory.mktemp("ft")
    path = d / "ftmod.py"
    path.write_text(SOURCE)
    result = pipeline.compile_module(path, d / "out", cost_rule=False)  # object-only setters: the cost policy would skip them (#150)
    assert result.extension is not None, result.skipped
    compiled = {f.name for f in result.module.functions}
    wanted = {"geta", "seta", "mk", "total", "fill", "edge", "fill_int", "fill_down_int", "edge_int", "rotate", "zero2",
              "pair_edge", "usek", "fresh", "vpick", "three", "bump1", "bump2", "seven", "order3", "sum3",
              "win1", "win2", "mon_probe"}
    assert wanted <= compiled, {n: result.skipped.get(n) for n in wanted - compiled}
    fns = {f.name: f for f in result.module.functions}
    assert fns["vpick"].virtual == ("c",) and fns["fresh"].virtual == ()   # #143: one virtual, one real
    return result, path, d


@pytest.fixture(scope="module")
def extension(built):
    return built[0].extension


def run_child(extension: Path, body: str, timeout: int = 180, env: dict | None = None) -> dict:
    script = LOADER + textwrap.dedent(body)
    e = dict(os.environ)
    e.pop("PYTHON_GIL", None)
    if os.environ.get("TP_FT_FORCE_GIL_OFF") == "1":     # red record: what the code does with no GIL
        e["PYTHON_GIL"] = "0"
    e.update(env or {})
    proc = subprocess.run([sys.executable, "-c", script, str(extension), str(STRESS)],
                          capture_output=True, text=True, timeout=timeout, env=e)
    assert proc.returncode == 0, f"child failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


pytestmark = pytest.mark.skipif(not FREE_THREADED, reason="needs a free-threaded CPython (3.15t)")


# --- the module declares it does not need the GIL ----------------------------------------------------

def test_generated_module_declares_gil_not_used(built):
    result, path, _ = built
    c_text = cgen.generate(result.module, path)
    assert re.search(r"\{\s*Py_mod_gil\s*,\s*Py_MOD_GIL_NOT_USED\s*\}", c_text)
    assert "Py_GIL_DISABLED" in c_text          # guarded: a GIL build still compiles


def test_importing_a_compiled_module_keeps_the_gil_off(extension):
    r = run_child(extension, """
        print(json.dumps({"before": True, "gil": sys._is_gil_enabled(),
                          "f": m.total([1.0, 2.0], 1)}))
    """)
    assert r["gil"] is False and r["f"] == 3.0


def test_no_runtime_warning_about_the_gil(extension):
    script = LOADER.replace("import faulthandler", "import warnings\nwarnings.simplefilter('error')\n"
                                                   "import faulthandler")
    proc = subprocess.run([sys.executable, "-c", script + "print('ok')", str(extension), "1"],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert "global interpreter lock" not in proc.stderr


# --- three or more list parameters (#255) -----------------------------------------------------------
# CPython's critical sections lock one or two objects, and the leader decision of 2026-11-13 excludes any
# other lock (design/typedpython.md 4.3.6). A function with three or more lists (ir.direct_lists) reads
# them element by element with PyList_GetItemRef, in program order, without copy-in or lock; in a pure
# one an element of another type deopts. One with an effect (ir.direct_writer, #255 (d2), agent
# proposal) stores element by element too and leaves through statement exits (test_direct_write.py).

def test_pure_three_and_seven_list_functions_compile(built):
    result, _, _ = built
    assert {"three", "seven", "order3", "sum3"} <= {f.name for f in result.module.functions}, \
        result.skipped


def test_three_list_parameters_with_an_effect_compile(built):
    # #255 (d2): was "stay interpreted" (#209) before the element-by-element stores
    result, _, _ = built
    assert "bump3" in {f.name for f in result.module.functions}, result.skipped.get("bump3")


def test_front_end_lowers_three_list_parameters_of_a_function_with_an_effect(tmp_path):
    # #255 (d2): was "gives a clear reason" (the function stayed interpreted) before
    from typedpython import ir
    p = tmp_path / "m.py"
    p.write_text("\n\n@compiled\ndef f(a: list[int], b: list[float], c: list[int]) -> None:\n"
                 "    a[0] = 1\n")
    m = frontend.lower(p)
    [f] = m.functions
    assert (f.name, f.pure, f.may_deopt, f.entry_globals) == ("f", False, False, ()), m.skipped
    assert ir.direct_writer(f)


def test_front_end_lowers_three_list_parameters_of_a_pure_function(tmp_path):
    p = tmp_path / "m.py"
    p.write_text("\n\n@compiled\ndef f(a: list[int], b: list[float], c: list[int]) -> int:\n"
                 "    return len(a)\n")
    m = frontend.lower(p)
    assert [(f.name, f.pure, f.may_deopt) for f in m.functions] == [("f", True, True)], m.skipped


def test_three_lists_with_an_entry_global_stay_interpreted(built):
    """A module global is read once at entry; the lists are read later, one element at a time, so the
    two reads could disagree with any interpreted order."""
    result, _, _ = built
    assert "three_k" not in {f.name for f in result.module.functions}
    reason = result.skipped["three_k"]
    assert "more than two list parameters" in reason and "global" in reason, reason


def test_two_list_parameters_still_compile(built):
    result, _, _ = built
    assert {"zero2", "pair_edge", "bump2"} <= {f.name for f in result.module.functions}


def _wrapper(c_text: str, name: str) -> str:
    start = c_text.index(f"static PyObject *tp_wrap_{name}(")
    return c_text[start:c_text.index("\n}\n", start)]


def test_direct_lists_take_no_lock_and_are_not_copied(built):
    result, path, _ = built
    c_text = cgen.generate(result.module, path)
    assert "tp_cs_begin(&tp_lock" in _wrapper(c_text, "zero2")          # two lists: unchanged
    for name in ("three", "seven", "order3"):
        w = _wrapper(c_text, name)
        assert "tp_cs_" not in w and "_array_enter" not in w and "_array_exit" not in w, w
        assert "PyList_CheckExact" in w, w
    assert "tp_list_ld_f64(l_a->list" in c_text


def _zero2_with_a_third_list(result):
    from typedpython import ir
    f = next(f for f in result.module.functions if f.name == "zero2")
    third = ir.ArrayParam("zs", ir.Type.I64_ARRAY, False)
    wide = dataclasses.replace(f, params=f.params + (third,))
    return wide, dataclasses.replace(result.module, functions=type(result.module.functions)([wide]), skipped={})


# Until #255 (d2) a third list parameter of a function with an effect was refused by the verifier and by
# cgen ("more than two": PyCriticalSection2 covers two objects). SPEC N-8 now compiles such a function
# element by element with no lock and no copy; what is still refused for three or more lists is pinned by
# the entry-global tests below (verify/array-direct).
def test_verifier_accepts_a_third_list_parameter_as_a_direct_writer(built):
    from typedpython import ir
    result, _, _ = built
    wide, mod = _zero2_with_a_third_list(result)
    assert ir.direct_writer(wide) and not ir.direct_writer(next(
        f for f in result.module.functions if f.name == "zero2"))
    proved, diags = verify.verify(mod)
    assert [f.name for f in proved.functions] == ["zero2"], diags
    assert not any("two" in d.message and "list" in d.message for d in diags), diags


def test_cgen_compiles_a_third_list_parameter_without_lock_or_copy(built):
    result, path, _ = built
    _, mod = _zero2_with_a_third_list(result)
    w = _wrapper(cgen.generate(mod, path), "zero2")
    assert "tp_cs_" not in w and "_array_enter" not in w and "_array_exit" not in w, w
    assert w.count("PyList_CheckExact") >= 3, w


def _three_with_entry_global(result):
    from typedpython import ir
    f = next(f for f in result.module.functions if f.name == "three")
    bad = dataclasses.replace(f, entry_globals=(ir.Param("K", ir.Type.I64),))
    return dataclasses.replace(result.module, functions=type(result.module.functions)([bad]), skipped={})


def test_verifier_rejects_direct_lists_with_an_entry_global(built):
    result, _, _ = built
    proved, diags = verify.verify(_three_with_entry_global(result))
    assert not proved.functions
    assert any(d.rule == verify.ARRAY_DIRECT and "entry global" in d.message for d in diags), diags


def test_cgen_refuses_direct_lists_with_an_entry_global(built):
    result, path, _ = built
    with pytest.raises(cgen.CGenError, match="entry global"):
        cgen.generate(_three_with_entry_global(result), path)


def test_three_and_seven_lists_match_the_interpreter(extension):
    r = run_child(extension, """
        import random
        rng = random.Random(255)
        interp = m.__typedpython_interpreted__
        def both(name, *args):
            out = []
            for fn in (getattr(m, name), interp[name]):
                try:
                    out.append(("ok", fn(*[list(a) if type(a) is list else a for a in args])))
                except Exception as e:
                    out.append((type(e).__name__, str(e)))
            return out
        before = m.__typedpython_deopts__
        bad = []
        for n in (0, 1, 2, 5, 40):
            ls = [[rng.uniform(-3.0, 3.0) for _ in range(n)] for _ in range(7)]
            for name, args in (("seven", ls), ("three", [list(range(n)), list(range(n + 1)), []]),
                               ("order3", ls[:3]), ("sum3", ls[:3])):
                c, i = both(name, *args)
                if c != i:
                    bad.append((name, n, c, i))
        same_list = [1.0, 2.0]
        if m.order3(same_list, same_list, same_list) != interp["order3"](same_list, same_list, same_list):
            bad.append("alias")
        compiled_deopts = m.__typedpython_deopts__ - before
        # deopts (then interpreted): an element of another type met by a read, a non-list argument
        ls = [[1.0, 2.0, 3.0] for _ in range(7)]
        ls[6] = [1.0, 2, 3.0]
        for name, args in (("seven", ls), ("three", [[1], (2, 3), [4]])):
            c, i = both(name, *args)
            if c != i:
                bad.append((name, "deopt", c, i))
        # an IndexError where the interpreter raises it (a shorter list), not a deopt
        for args in ([[1.0], [], [2.0]], [[], [1.0], [2.0]]):
            c, i = both("sum3", *args)
            if c != i or c[0] != "IndexError":
                bad.append(("sum3", "index", c, i))
        print(json.dumps({"bad": repr(bad), "deopts": compiled_deopts,
                          "deopted": m.__typedpython_deopts__ - before - compiled_deopts}))
    """)
    assert r == {"bad": "[]", "deopts": 0, "deopted": 2}, r


# --- concurrent calls --------------------------------------------------------------------------------

def test_private_lists_in_many_threads(extension):
    r = run_child(extension, """
        N, ROUNDS = 8, 40 * STRESS
        bad = []
        def work(k):
            def go():
                xs = [float(k * 1000 + i) for i in range(500)]
                want = sum(xs)
                for _ in range(ROUNDS):
                    if m.total(xs, 3) != want * 3:
                        bad.append(("total", k))
                    m.fill(xs, float(k))
                    if xs != [float(k)] * 500:
                        bad.append(("fill", k))
                    xs[:] = [float(k * 1000 + i) for i in range(500)]
            return go
        errs = run_threads([work(k) for k in range(N)])
        print(json.dumps({"bad": bad, "errs": errs}))
    """)
    assert r == {"bad": [], "errs": []}


def test_shared_list_only_read(extension):
    r = run_child(extension, """
        shared = [float(i) * 0.5 for i in range(2000)]
        want = sum(shared) * 5
        bad = []
        def go():
            for _ in range(60 * STRESS):
                v = m.total(shared, 5)
                if v != want:
                    bad.append(v)
        errs = run_threads([go for _ in range(8)])
        print(json.dumps({"bad": bad[:3], "errs": errs, "gil": sys._is_gil_enabled()}))
    """)
    assert r == {"bad": [], "errs": [], "gil": False}


def test_shared_list_writers_and_readers_see_whole_calls(extension):
    """`fill` writes every element in one call, `edge` reads the first and last. A call whose loops stay
    below TP_POLL_INTERVAL holds the list's critical section from copy-in to write-back, so a reader
    sees a state between two whole calls: first == last, always. (A longer loop polls and releases it
    between chunks since #152, as an interpreted loop's list stores are visible one by one; that is
    CPython's behaviour, so this test keeps the list below the interval.)"""
    r = run_child(extension, """
        shared = [0.0] * 4000   # below TP_POLL_INTERVAL: one call is one critical section (#152)
        torn = []
        stop = False
        def writer(v):
            def go():
                for i in range(40 * STRESS):
                    m.fill(shared, v + i)
            return go
        def reader():
            while not stop:
                d = m.edge(shared)
                if d != 0.0:
                    torn.append(d)
        def driver():
            global stop
            errs = run_threads([writer(1000.0 * k) for k in range(1, 4)])
            stop = True
            return errs
        rs = [threading.Thread(target=lambda: errs_r.extend(run_threads([reader] * 3)))]
        errs_r = []
        rs[0].start()
        errs = driver()
        rs[0].join()
        print(json.dumps({"torn": len(torn), "errs": errs + errs_r}))
    """)
    assert r == {"torn": 0, "errs": []}


def test_shared_list_int_writers_and_readers(extension):
    r = run_child(extension, """
        shared = [0] * 4000   # below TP_POLL_INTERVAL: one call is one critical section (#152)
        torn = []
        stop = False
        def writer(v):
            def go():
                for i in range(40 * STRESS):
                    m.fill_int(shared, v + i)
            return go
        def reader():
            while not stop:
                d = m.edge_int(shared)
                if d != 0:
                    torn.append(d)
        errs_r = []
        rt = threading.Thread(target=lambda: errs_r.extend(run_threads([reader] * 3)))
        rt.start()
        errs = run_threads([writer(1000 * k) for k in range(1, 4)])
        stop = True
        rt.join()
        print(json.dumps({"torn": len(torn), "errs": errs + errs_r}))
    """)
    assert r == {"torn": 0, "errs": []}


def test_shared_list_read_modify_write_equals_a_serialisation(extension):
    """`rotate` is a read-modify-write of the whole list: T calls from any threads must leave the
    list rotated by exactly T (a lost update or a torn copy would not)."""
    r = run_child(extension, """
        n = 64
        shared = [float(i) for i in range(n)]
        T_PER, THREADS = 150 * STRESS, 6
        errs = run_threads([(lambda: [m.rotate(shared) for _ in range(T_PER)])
                            for _ in range(THREADS)])
        k = (T_PER * THREADS) % n
        want = [float(i) for i in list(range(k, n)) + list(range(k))]
        print(json.dumps({"ok": shared == want, "errs": errs, "deopts": m.__typedpython_deopts__}))
    """)
    # (the deopt count is reported, not asserted: a red run says whether the interpreted original, which takes no
    # lock, ran; CI windows shard of pmp18 45973628546 was red here once)
    assert r["ok"] is True and r["errs"] == [], r


def test_the_monitoring_cache_is_per_thread_and_never_stale(extension):
    """tp_traced caches whether a sys.monitoring tool listens, per monitoring version. While the version a thread
    sees is unchanged since its last check, the cached answer must be the one for that version, whatever other
    threads checked meanwhile: a call made while a PY_START tool listens for the whole call must run the interpreted
    original (the event fires). The main thread switches the tool on and off while workers call; a phase number
    that is odd only while the events are on (raised after switching on, before switching off) tells a worker its
    call ran entirely inside an "on" span. A cache shared by every thread without synchronisation (the statics of
    before) can keep a stale "off" after concurrent checks (agent proposal, not owner-confirmed)."""
    r = run_child(extension, """
        mon = sys.monitoring
        TOOL = 4
        mon.use_tool_id(TOOL, "tp-stale-test")
        orig = m.__typedpython_interpreted__["mon_probe"].__code__
        seen = {}
        def cb(code, offset):
            if code is orig:
                t = threading.get_ident()
                seen[t] = seen.get(t, 0) + 1
        mon.register_callback(TOOL, mon.events.PY_START, cb)
        phase = [0]
        stop = [False]
        stale = []
        calls = [0]
        checked = {}
        retried = []
        interp = m.__typedpython_interpreted__["mon_probe"]
        def worker():
            t = threading.get_ident()
            n = 0
            interp(1)       # this thread's bytecode copy of the original exists before the first "on" span
            while not stop[0]:
                p0 = phase[0]
                c0 = seen.get(t, 0)
                m.mon_probe(1)
                n += 1
                if p0 % 2 == 1 and phase[0] == p0:
                    checked[t] = checked.get(t, 0) + 1
                    if seen.get(t, 0) == c0:
                        # No event on this call. A stale cache keeps its answer for the whole span (the version
                        # does not move), so every further call of the same span misses too; a one-off miss of
                        # CPython's own lazy instrumentation of this thread's bytecode copy does not repeat.
                        # Only a span that never delivers counts as stale.
                        for _ in range(8):
                            m.mon_probe(1)
                            if phase[0] != p0 or seen.get(t, 0) != c0:
                                break
                        else:
                            stale.append(p0)
                        if phase[0] == p0 and seen.get(t, 0) != c0:
                            retried.append(p0)
            calls[0] += n
        rt = threading.Thread(target=lambda: errs.extend(run_threads([worker] * 6)))
        errs = []
        rt.start()
        for i in range(60 * STRESS):
            mon.set_events(TOOL, mon.events.PY_START)
            phase[0] += 1
            time.sleep(0.0005)
            phase[0] += 1
            mon.set_events(TOOL, 0)
            time.sleep(0.0005)
        stop[0] = True
        rt.join()
        mon.register_callback(TOOL, mon.events.PY_START, None)
        mon.free_tool_id(TOOL)
        print(json.dumps({"stale": len(stale), "errs": errs, "checked": sum(checked.values()), "retried": len(retried)}))
    """)
    assert r["stale"] == 0 and r["errs"] == [] and r["checked"] > 0, r
    print("monitoring stress", r)


def test_two_shared_lists(extension):
    r = run_child(extension, """
        a = [7] * 3000
        b = [9] * 3000
        bad = []
        def zero():
            for _ in range(30 * STRESS):
                m.zero2(a, b)
                m.zero2(b, a)             # the opposite order: the two-list section is ordered
                a[:] = [7] * 3000
                b[:] = [9] * 3000
        def look():
            for _ in range(200 * STRESS):
                d = m.pair_edge(a, b)
                if d not in (7 - 9, 0, 7, -9):
                    bad.append(d)
        errs = run_threads([zero, zero, look, look])
        print(json.dumps({"bad": bad, "errs": errs}))
    """)
    assert r == {"bad": [], "errs": []}


# Stores of a compiled function seen by element reads that take no lock (#391, design/typedpython.md
# 4.3.6 사). `fill_down_int` stores xs[n-1], ..., xs[0] (program order, top index first) with a value
# that grows from call to call; a reader reads xs[0] and then xs[-1] with the interpreter's a[i], a
# seq_cst load without the list's lock, of slots the writer stores with release stores. Having seen a
# call's xs[0] (its last store) the reader must see that call's xs[-1] (an earlier store) or a later
# one: y >= x, in every interleaving of the interpreted function. A write-back of the dirty slots in
# index order at the end of the call stores xs[0] first and can show x > y. The values are small ints
# (0..199), immortal objects, so the reader's lock-free increment never fails; a fresh float or a big
# int created by the writer would make it fall back to the list's lock (shared refcount 0), which waits
# for the call and hides the order. The list stays below TP_POLL_INTERVAL: one call, one section.
DOWN_BODY = """
    N = 4000
    box = [None]
    stop = False
    def writer():
        global stop
        for r in range(ROUNDS):
            xs = [0] * N
            box[0] = xs
            for v in range(1, 200):
                m.fill_down_int(xs, v)
        stop = True
    bad = []
    seen = [0]
    def reader():
        while True:
            done = stop
            xs = box[0]
            if xs is not None:
                x = xs[0]
                y = xs[-1]
                seen[0] += 1
                if y < x:
                    bad.append((x, y))
            if done:
                break
    d0 = m.__typedpython_deopts__
    errs = run_threads([writer, reader, reader, reader])
    print(json.dumps({"bad": len(bad), "first": bad[:3], "seen": seen[0], "errs": errs,
                      "deopts": m.__typedpython_deopts__ - d0}))
"""


def test_list_stores_reach_lock_free_readers_in_program_order(extension):
    r = run_child(extension, DOWN_BODY.replace("ROUNDS", "(20 * STRESS)"))
    assert r["bad"] == 0 and r["errs"] == [] and r["seen"] > 0 and r["deopts"] == 0, r   # compiled calls


def test_list_parameter_stores_are_written_through(built):
    """Every store into a list parameter goes through tp_i64_array_st / tp_f64_array_st, which writes
    it into the list at once on a free-threaded build (TP_LIST_WRITE_THROUGH); no store only sets a
    dirty bit outside a parallel region's worker."""
    result, path, _ = built
    c_text = cgen.generate(result.module, path)
    for name in ("fill_down_int", "fill", "rotate", "zero2"):
        head = re.search(rf"^static int tp_impl_{name}\([^\n]*\)\n\{{\n", c_text, re.M)
        assert head is not None, name
        impl = c_text[head.end():c_text.index("\n}\n", head.end())]
        assert "_array_st(l_" in impl and "->dirty[" not in impl, impl
    h = (cbuild.RUNTIME_DIR / "tp_runtime.h").read_text()
    assert "#if defined(Py_GIL_DISABLED)\n#define TP_LIST_WRITE_THROUGH 1" in h


@pytest.mark.race_mutant
def test_mutant_without_write_through_is_caught(built, tmp_path):
    """The mutation of #391: the runtime with TP_LIST_WRITE_THROUGH off (the deferred write-back in
    index order, as before the change) must be caught by the program-order test."""
    result, path, _ = built
    h = (cbuild.RUNTIME_DIR / "tp_runtime.h").read_text()
    g = h.replace("#if defined(Py_GIL_DISABLED)\n#define TP_LIST_WRITE_THROUGH 1",
                  "#if 0\n#define TP_LIST_WRITE_THROUGH 1")
    assert g != h
    d = tmp_path / "rt"
    d.mkdir()
    (d / "tp_runtime.h").write_text(g)
    so = cbuild.build(cgen.generate(result.module, path), "ftmod", tmp_path / "mut", runtime_dir=d)
    caught = False
    for _ in range(3):
        r = run_child(so, DOWN_BODY.replace("ROUNDS", "40"))
        if r["bad"]:
            caught = True
            break
    assert caught, "the mutant (deferred write-back in index order) was not caught"


# Three shared lists read element by element (#255). The writer stores c[0] and then a[0], each one
# atomic store, with a growing value; order3 reads a[0] and then c[0]. The interpreter (and every
# compiled execution equal to an interleaving of it) sees c[0] >= a[0]: having seen the writer's a[0]
# it must see its earlier c[0]. A read out of program order (a copy of c taken before the read of a,
# as a per-list copy-in would do) can see a new a[0] with an old c[0]: the mutant below.
ORDER_BODY = """
    a = [0.0]
    b = [0.0]
    c = [0.0]
    stop = False
    N = WRITES
    def writer():
        global stop
        for k in range(1, N):
            c[0] = float(k)
            a[0] = float(k)
        stop = True
    bad = []
    calls = [0]
    def reader():
        while True:
            done = stop
            d = m.order3(a, b, c)
            calls[0] += 1
            if d < 0.0:
                bad.append(d)
            if done:
                break
    errs = run_threads([writer, reader, reader, reader])
    print(json.dumps({"bad": len(bad), "calls": calls[0], "errs": errs}))
"""


def test_three_lists_are_read_in_program_order(extension):
    r = run_child(extension, ORDER_BODY.replace("WRITES", "(200000 * STRESS)"))
    assert r["bad"] == 0 and r["errs"] == [] and r["calls"] > 0, r


def _read_order_mutant(built, tmp: Path) -> Path:
    """order3 with its reads of a[0] and c[0] swapped (c first), in its impl and its fast twin."""
    result, path, _ = built
    c_text = cgen.generate(result.module, path)
    ra = "    tp_s = tp_list_ld_f64(l_a->list, INT64_C(0), &tp_t0);\n"
    rc = "    tp_s = tp_list_ld_f64(l_c->list, INT64_C(0), &tp_t2);\n"
    out, pos, done = [], 0, 0
    for head in re.finditer(r"^static (?:inline )?int tp_f?impl_order3\([^\n]*\)\n\{\n", c_text, re.M):
        end = c_text.index("\n}\n", head.end())
        body = c_text[head.end():end]
        assert body.count(ra) == 1 and body.count(rc) == 1 and body.count("    l_x = tp_t0;\n") == 1, body
        body = (body.replace(ra, "@A@").replace(rc, ra).replace("@A@", rc)       # c read first, a last
                .replace("    l_x = tp_t0;\n", "").replace("    l_z = tp_t2;\n", "")
                .replace("    tp_t3 = l_z - l_x;\n", "    l_z = tp_t2;\n    l_x = tp_t0;\n    tp_t3 = l_z - l_x;\n"))
        assert "    l_x = tp_t0;\n" in body, body
        out += [c_text[pos:head.end()], body]
        pos = end
        done += 1
    assert done >= 1, "order3's impl not found in the generated C"
    out.append(c_text[pos:])
    return cbuild.build("".join(out), "ftmod", tmp / "read_order", ext_suffix=None)


@pytest.mark.race_mutant
def test_mutant_reading_out_of_program_order_is_caught(built, tmp_path):
    so = _read_order_mutant(built, tmp_path)
    caught = False
    for _ in range(3):
        r = run_child(so, ORDER_BODY.replace("WRITES", "400000"))
        if r["bad"]:
            caught = True
            break
    assert caught, "the mutant (c[0] read before a[0]) was not caught"


def test_element_of_another_type_deopts_under_a_concurrent_writer(extension):
    """b[0] flips between 1 and 1.0 while sum3 reads it: every result is 3.0 (the interpreter's, after
    a deopt when the read meets the int), never a float read out of an int."""
    r = run_child(extension, """
        a, b, c = [1.0], [1], [1.0]
        stop = False
        def writer():
            global stop
            for k in range(100000 * STRESS):
                b[0] = 1 if k % 2 else 1.0
            stop = True
        bad = []
        before = m.__typedpython_deopts__
        def reader():
            while True:
                done = stop
                v = m.sum3(a, b, c)
                if v != 3.0:
                    bad.append(v)
                if done:
                    break
        errs = run_threads([writer, reader, reader])
        print(json.dumps({"bad": bad[:3], "errs": errs, "deopted": m.__typedpython_deopts__ > before}))
    """)
    assert r == {"bad": [], "errs": [], "deopted": True}, r


def test_mutant_without_the_element_type_check_is_caught(built, tmp_path):
    """The weakest point of the element-by-element read: tp_list_ld_f64's exact-float check. Without
    it an int element is read as a double (deterministic, no race needed)."""
    result, path, _ = built
    h = (cbuild.RUNTIME_DIR / "tp_runtime.h").read_text()
    check = ("    if (!PyFloat_CheckExact(v)) {\n        Py_DECREF(v);\n        return 1;\n    }\n"
             "    *out = PyFloat_AS_DOUBLE(v);\n")
    assert h.count(check) == 1
    d = tmp_path / "rt"
    d.mkdir()
    (d / "tp_runtime.h").write_text(h.replace(check, "    *out = PyFloat_AS_DOUBLE(v);\n"))
    so = cbuild.build(cgen.generate(result.module, path), "ftmod", tmp_path / "mut", runtime_dir=d)
    body = """
        print(json.dumps({"v": m.sum3([1.0], [1], [1.0])}))
    """
    assert run_child(result.extension, body) == {"v": 3.0}
    try:
        caught = run_child(so, body, timeout=60)["v"] != 3.0
    except (AssertionError, subprocess.TimeoutExpired):
        caught = True
    assert caught, "the mutant (no exact-float check) was not caught"


def test_caller_held_critical_section(extension):
    """list.sort holds the list's critical section while it calls the key (listobject.c, @critical_section
    on list_sort_impl, and it empties the list meanwhile). A key that calls a three-list function with
    that list, with a list of an outer sort, or with other lists, must not wait for its own thread, and
    every call returns or raises what the interpreted function does in the same situation."""
    r = run_child(extension, """
        interp = m.__typedpython_interpreted__
        def run(fn):
            log = []
            def call(*args):
                try:
                    log.append(("ok", fn(*args)))
                except Exception as e:
                    log.append((type(e).__name__, str(e)))
            a = [3.0, 1.0, 2.0]
            b = [5.0] * 4
            c = [7.0] * 4
            a.sort(key=lambda v: (call(a, b, c), call(b, a, c), call(b, c, b), v)[3])
            outer = [2.0, 1.0]
            inner = [5.0, 4.0, 6.0]
            def k_inner(w):
                call(outer, b, inner)
                call(b, c, b)
                return w
            def k_outer(v):
                inner.sort(key=k_inner)
                call(c, b, c)
                return v
            outer.sort(key=k_outer)
            return log, a, b, c, outer, inner
        got = run(m.order3)
        want = run(interp["order3"])
        print(json.dumps({"same": got == want, "got": repr(got)}))
    """, timeout=120)
    assert r["same"], r["got"]


def test_shared_objects_concurrent_fieldset_and_fieldget(extension):
    r = run_child(extension, """
        cell = m.Cell((0,), None)
        written = {(k, i) for k in range(1, 7) for i in range(200 * STRESS)} | {(0,)}
        bad = []
        def writer(k):
            def go():
                for i in range(200 * STRESS):
                    m.seta(cell, (k, i))
            return go
        def reader():
            for _ in range(2000 * STRESS):
                v = m.geta(cell)
                if v not in written:
                    bad.append(v)
        def maker():
            for i in range(500 * STRESS):
                c = m.mk((i,), [i])
                if c.a != (i,) or c.b != [i]:
                    bad.append(("mk", i))
        errs = run_threads([writer(k) for k in range(1, 4)] + [reader] * 3 + [maker] * 2)
        print(json.dumps({"bad": [repr(x) for x in bad[:3]], "errs": errs}))
    """)
    assert r == {"bad": [], "errs": []}


def test_class_modified_while_threads_read_fields(extension):
    r = run_child(extension, """
        cell = m.Cell(11, 22)
        stop = False
        bad = []
        started = threading.Barrier(5)          # 4 readers + the modifier
        def reader():
            started.wait()
            while True:                          # at least one pass after the last modification
                done = stop
                if m.geta(cell) != 11:
                    bad.append("get")
                c = m.mk(1, 2)
                if (c.a, c.b) != (1, 2):
                    bad.append("mk")
                m.seta(cell, 11)
                if done:
                    break
        def modifier():
            global stop
            started.wait()                       # without this it can finish before any reader runs
            for i in range(300 * STRESS):
                m.Cell.counter = i               # every assignment moves the class's version tag
                if i % 7 == 0:
                    m.Cell.other = lambda self: i
            stop = True
        errs_r = []
        rt = threading.Thread(target=lambda: errs_r.extend(run_threads([reader] * 4)))
        rt.start()
        errs = run_threads([modifier])
        rt.join()
        info = m.__typedpython_class_info__()["Cell"]
        print(json.dumps({"bad": bad[:3], "errs": errs + errs_r, "compiled": info["compiled"],
                          "refreshed": info["refreshed"] > 0}))
    """)
    assert r == {"bad": [], "errs": [], "compiled": True, "refreshed": True}


def test_global_rebinding_with_the_dict_watcher(extension):
    """The thread that rebinds `Cell` calls `mk` right after: it must see its own rebinding, however
    many other threads are refreshing the global's cache at the same moment."""
    r = run_child(extension, """
        stop = False
        bad = []
        def hammer():
            while not stop:
                c = m.mk(1, 2)
                if type(c).__name__ not in ("Cell", "Twin") or (c.a, c.b) != (1, 2):
                    bad.append("hammer")
        errs_r = []
        ht = threading.Thread(target=lambda: errs_r.extend(run_threads([hammer] * 4)))
        ht.start()
        orig = m.Cell
        for i in range(10000 * STRESS):
            m.Cell = m.Twin if i % 2 == 0 else orig
            want = "Twin" if i % 2 == 0 else "Cell"
            got = type(m.mk(1, 2)).__name__
            if got != want:
                bad.append((i, got, want))
        stop = True
        ht.join()
        print(json.dumps({"bad": bad[:3], "errs": errs_r}))
    """)
    assert r == {"bad": [], "errs": []}


def test_deopt_counter_does_not_lose_updates(extension):
    r = run_child(extension, """
        N, M = 8, 300 * STRESS
        before = m.__typedpython_deopts__
        res = []
        def go():
            for _ in range(M):
                res.append(m.usek(1.5))        # a float for an int parameter: deopt, interpreted
        errs = run_threads([go for _ in range(N)])
        print(json.dumps({"deopts": m.__typedpython_deopts__ - before, "want": N * M,
                          "same": set(res) == {4.5}, "errs": errs}))
    """)
    assert r["errs"] == [] and r["same"]
    assert r["deopts"] == r["want"]


def test_entry_global_rebinding_in_another_thread(extension):
    r = run_child(extension, """
        stop = False
        bad = []
        def reader():
            while not stop:
                v = m.usek(10)
                if v not in (13, 110, 1010):
                    bad.append(v)
        errs_r = []
        rt = threading.Thread(target=lambda: errs_r.extend(run_threads([reader] * 4)))
        rt.start()
        for i in range(3000 * STRESS):
            m.K = (3, 100, 1000)[i % 3]
        stop = True
        rt.join()
        print(json.dumps({"bad": bad[:3], "errs": errs_r}))
    """)
    assert r == {"bad": [], "errs": []}


# --- #390: nothing in the lists' window waits for another object's lock ----------------------------
# A function with one or two list parameters holds their critical section from the copy-in to the
# write-back. A wait for any other lock inside that window detaches the thread (PyMutex_Lock,
# Python/lock.c), and detaching releases every critical section the thread holds
# (Python/pystate.c, _PyCriticalSection_SuspendAll in Python/critical_section.c): another thread can
# then write the list, and the write-back overwrites that write with the value copied in before it.
#
# win1 stores a[0] and then reads a[1] into a[2] (win2: into b[0]); the writer stores a[1] and then
# a[0]. If the final a[0] is the function's (its store came after the writer's a[0], so after the
# writer's a[1]), its later read of a[1] must see 99. a[0] == G1 with a[2] (b[0]) == 0 is a lost
# write: no interleaving of the interpreted function gives it.
#
# The wait is forced, not timed: a thread holds the module dict's critical section (dict setitem
# hashes the key inside it, dictobject.c _PyDict_SetItem_Take2 / setitem_take2_lock_held; the key's
# __hash__ spins there, attached, then raises so nothing is inserted). G1 is a fresh int made by the
# main thread, so its shared refcount is 0: another thread's lock-free dict read of it cannot take a
# reference and falls back to the dict's critical section (dictobject.c _Py_dict_lookup_threadsafe,
# `read_failed`), which is held.
#
# Red before the fix (develop 9376f96a, read from the generated C, not run here): the wrapper took the
# list's section, copied the list in, then read G1 with tp_global; that read waited for the held dict,
# the list's section was suspended, the writer's two stores went through, and the write-back left
# a == [G1, 99, 0] (win2: b == [0]). After the fix the wrapper reads G1 in the module dict's section
# BEFORE it takes the lists' section, so it waits holding nothing and copies in the writer's values.
WINDOW_BODY = """
    import gc
    gc.disable()                       # a stop-the-world collection would make the holder let go
    st = [0, 0]
    class Hold:
        def __hash__(self):
            st[0] = 1
            while not st[1]:
                pass
            raise RuntimeError("released")
    def hold():
        try:
            vars(m)[Hold()] = 0
        except Exception:
            pass
    out = []
    for k in range(ROUNDS):
        for two in (False, True):
            a = [0, 0, 0]
            b = [0]
            g = int(str(10 ** 12 + k))     # made here: shared refcount 0
            m.G1 = g
            st[0] = st[1] = 0
            h = threading.Thread(target=hold)
            h.start()
            while not st[0]:
                time.sleep(0.001)
            done = []
            def call():
                if two:
                    m.win2(a, b)
                else:
                    m.win1(a)
                done.append(1)
            w = threading.Thread(target=call)
            w.start()
            time.sleep(0.2)
            blocked = not done              # the call waits for the module dict
            wrote = []
            def writer():
                a[1] = 99
                a[0] = 99
                wrote.append(1)
            x = threading.Thread(target=writer)
            x.start()
            x.join(5)
            in_time = bool(wrote)           # the writer was not held up by the call
            st[1] = 1
            h.join()
            w.join()
            x.join()
            second = b[0] if two else a[2]
            out.append({"two": two, "blocked": blocked, "in_time": in_time, "a0_is_g": a[0] == g,
                        "second": second})
    print(json.dumps({"rounds": out}))
"""


def test_list_window_does_not_wait_for_the_module_dict(extension):
    r = run_child(extension, WINDOW_BODY.replace("ROUNDS", str(3 * STRESS)), timeout=120)["rounds"]
    # preconditions: each call met the held dict, and the writer wrote while the call waited
    assert r and all(x["blocked"] and x["in_time"] for x in r), r
    lost = [x for x in r if x["a0_is_g"] and x["second"] == 0]
    assert not lost, r


def test_list_window_reads_entry_globals_before_the_lock(built):
    """The C behind the test above: in a wrapper that holds lists, the entry globals are read (in the
    module dict's section, with the epoch) before tp_cs_begin, never with tp_global inside the window,
    and the epoch is compared after the copy-in. A function without lists keeps tp_global (usek)."""
    result, path, _ = built
    c_text = cgen.generate(result.module, path)
    for name in ("win1", "win2"):
        w = _wrapper(c_text, name)
        lock = w.index("tp_cs_begin(&tp_lock")
        assert "tp_global(" not in w, w
        assert w.index("tp_eg_snapshot(") < lock, w
        assert w.index("tp_eg_current(", lock) > w.index("_array_enter(", lock), w
    assert "tp_global(" in _wrapper(c_text, "usek")
    assert '"G1"' in c_text[c_text.index("tp_watch_names[]"):][:400]     # G1 moves the epoch


def test_list_functions_that_could_wait_in_the_window_stay_interpreted(built):
    """An OBJ global read (the cached read's fill locks the module and builtins dicts) and a call of a
    function with entry globals (read at the call) would run inside the lists' window."""
    result, _, _ = built
    names = {f.name for f in result.module.functions}
    for name in ("glob_win", "callee_eg_win"):
        assert name not in names
        assert "critical section" in result.skipped[name], result.skipped[name]


def test_verifier_and_cgen_refuse_a_wait_in_the_window(built):
    result, path, _ = built
    lowered = frontend.lower(path)
    for name in ("glob_win", "callee_eg_win"):
        keep = [f for f in lowered.functions if f.name in (name, "usek")]
        mod = dataclasses.replace(lowered, functions=type(lowered.functions)(keep), skipped={})
        proved, diags = verify.verify(mod)
        assert name not in {f.name for f in proved.functions}
        assert any(d.function == name and d.rule == verify.ARRAY_WAIT for d in diags), diags
        with pytest.raises(cgen.CGenError, match="critical section"):
            cgen.generate(mod, path)


# --- the mutation: without the list's critical section the shared-list test must fail ----------------

def _mutant(built, tmp: Path, drop: str) -> Path:
    result, path, _ = built
    c_text = cgen.generate(result.module, path)
    kept = [ln for ln in c_text.split("\n") if drop not in ln]
    assert len(kept) < len(c_text.split("\n")), f"{drop} not found in the generated C"
    return cbuild.build("\n".join(kept), "ftmod", tmp / drop, ext_suffix=None)


@pytest.mark.race_mutant
def test_mutant_without_the_array_critical_section_is_caught(built, tmp_path):
    so = _mutant(built, tmp_path, "tp_cs_begin")
    detected = False
    for _ in range(3):
        try:
            r = run_child(so, """
                shared = [0.0] * 20000
                torn = []
                stop = False
                def writer(v):
                    def go():
                        for i in range(60):
                            m.fill(shared, v + i)
                    return go
                def reader():
                    while not stop:
                        d = m.edge(shared)
                        if d != 0.0:
                            torn.append(d)
                errs_r = []
                rt = threading.Thread(target=lambda: errs_r.extend(run_threads([reader] * 3)))
                rt.start()
                errs = run_threads([writer(1000.0 * k) for k in range(1, 4)])
                stop = True
                rt.join()
                print(json.dumps({"torn": len(torn)}))
            """)
            detected = r["torn"] > 0
        except AssertionError:
            detected = True                      # a crash is a detection too
        if detected:
            break
    assert detected, "the mutant (no critical section around copy-in) was not caught"


# Mutant-build-only scheduling helpers (#399). A mutant of the real header may contain these; the real
# header never does. TP_MUT_YIELD gives up the CPU (POSIX sched_yield, Windows SwitchToThread) so the
# thread a mutant waits for can run even when the runner has fewer vCPUs than runnable threads.
# TP_MUT_SPIN_MAX bounds every wait, so a mutant never hangs: it only loses the widened window.
_MUT_PRELUDE = """#include <Python.h>
#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#define TP_MUT_YIELD() ((void)SwitchToThread())
#else
#include <sched.h>
#define TP_MUT_YIELD() ((void)sched_yield())
#endif
#define TP_MUT_SPIN_MAX 4000000L
"""


def _with_mut_prelude(h: str) -> str:
    assert h.count("#include <Python.h>\n") == 1
    return h.replace("#include <Python.h>\n", _MUT_PRELUDE, 1)


def _racy_runtime(tmp: Path, *, drop_dict_lock: bool, plain_epoch: bool, hold_watch_open: bool = False) -> Path:
    """A copy of tp_runtime.h with one #159 protection removed (the mutation of that protection).

    hold_watch_open (the dict-lock mutant only) makes the window deterministic. The real code is
    sound because the watcher (which moves tp_globals_epoch) and the store of the new binding both
    run under the dict's lock, which tp_class_global_ok also takes. Without that lock the race needs
    bump < reader's epoch load < reader's lookup < store, and the writer's bump-to-store gap is a few
    tens of nanoseconds: a reader gets into it only by luck, and on a 3-4 vCPU runner with seven
    runnable threads it rarely does. So the mutant build itself holds the gap open: right after the
    watcher moves the epoch it waits (bounded, yielding) until another thread has looked the old
    binding up under the new epoch AND remembered it in rt->gepoch. Only then does the store of the
    new binding go ahead. The remembered binding is then stale by construction."""
    h = (cbuild.RUNTIME_DIR / "tp_runtime.h").read_text()
    g = h
    if drop_dict_lock:
        # only tp_class_global_ok's section: tp_eg_snapshot (#390) opens the same dict's section too
        locked = ("    Py_BEGIN_CRITICAL_SECTION(module_dict);\n"
                  "    epoch = tp_atomic_load_u64(&tp_globals_epoch);\n"
                  "    rc = PyDict_GetItemRef(module_dict, name, &v);     /* strong */\n"
                  "    Py_END_CRITICAL_SECTION();\n")
        assert g.count(locked) == 1
        g = g.replace(locked, "".join(line + "\n" for line in locked.split("\n")[1:3]))
    if plain_epoch:
        g = g.replace("tp_atomic_add_u64(&tp_globals_epoch, 1);", "tp_globals_epoch++;")
        g = g.replace("tp_atomic_load_u64(&tp_globals_epoch)", "tp_globals_epoch")
        g = g.replace("tp_atomic_load_u64(&rt->gepoch)", "rt->gepoch")
        g = g.replace("tp_atomic_store_u64(&rt->gepoch, epoch)", "rt->gepoch = epoch")
    if hold_watch_open:
        assert drop_dict_lock and not plain_epoch
        g = _with_mut_prelude(g)
        decl = "static uint64_t tp_globals_epoch = 1;\n"
        assert g.count(decl) == 1
        g = g.replace(decl, decl + "static uint64_t tp_mut_looked = 0;   /* mutant only: last epoch a reader remembered */\n"
            "#define TP_MUT_HOLD_OPEN() do { uint64_t want_ = tp_atomic_load_u64(&tp_globals_epoch); long n_; \\\n"
            "    for (n_ = 0; n_ < TP_MUT_SPIN_MAX && tp_atomic_load_u64(&tp_mut_looked) < want_; n_++) { \\\n"
            "        if ((n_ & 63) == 63) { TP_MUT_YIELD(); } } } while (0)\n")
        bump = "tp_atomic_add_u64(&tp_globals_epoch, 1);\n"
        assert g.count(bump) == 2
        g = g.replace(bump, "tp_atomic_add_u64(&tp_globals_epoch, 1);\n    TP_MUT_HOLD_OPEN();\n")
        remember = "        tp_atomic_store_u64(&rt->gepoch, epoch);\n    }\n    return rc;"
        assert g.count(remember) == 1
        g = g.replace(remember, "        tp_atomic_store_u64(&rt->gepoch, epoch);\n"
                      "        tp_atomic_store_u64(&tp_mut_looked, epoch);\n    }\n    return rc;")
    assert g != h
    d = tmp / "rt"
    d.mkdir(parents=True, exist_ok=True)
    (d / "tp_runtime.h").write_text(g)
    return d


@pytest.mark.race_mutant
def test_mutant_without_the_dict_critical_section_is_caught(built, tmp_path):
    """Without the critical section around the epoch read and the global lookup, a thread can
    remember a binding the rebinding thread has already replaced (the watcher fires before the store)."""
    result, path, _ = built
    rt = _racy_runtime(tmp_path, drop_dict_lock=True, plain_epoch=False, hold_watch_open=True)
    so = cbuild.build(cgen.generate(result.module, path), "ftmod", tmp_path / "mut", runtime_dir=rt)
    body = """
        stop = False
        bad = []
        def hammer():
            while not stop:
                m.mk(1, 2)
        ht = threading.Thread(target=lambda: run_threads([hammer] * 6))
        ht.start()
        orig = m.Cell
        for i in range(20000):
            m.Cell = m.Twin if i % 2 == 0 else orig
            if type(m.mk(1, 2)).__name__ != ("Twin" if i % 2 == 0 else "Cell"):
                bad.append(i)
                break
        stop = True
        ht.join()
        print(json.dumps({"stale": len(bad)}))
    """
    stale = 0
    for _ in range(3):
        stale = run_child(so, body)["stale"]
        if stale:
            break
    assert stale > 0, "the mutant (no dict critical section) was not caught"


@pytest.mark.race_mutant
def test_mutant_with_a_borrowed_field_read_is_caught(built, tmp_path):
    """#193 (SPEC N-12): a field read of a shared object must take a strong reference
    (PyMember_GetOne). A borrowed read (load the slot, take the reference later) lets a writer
    replace the slot and free the old value in between; the concurrent FieldGet test must see it."""
    result, path, _ = built
    h = (cbuild.RUNTIME_DIR / "tp_runtime.h").read_text()
    good = "    return PyMember_GetOne((const char *)obj, m);\n"
    assert good in h
    # The window is held open until the writer has replaced the slot (bounded, yielding), so the old
    # value has lost the slot's reference before the borrowed pointer is turned into a reference: the
    # mutant always resurrects a dead object (and every later release of it is a second dealloc),
    # instead of relying on a writer that happens to run inside a fixed-length spin.
    racy = ("    PyObject *v = *(PyObject *volatile *)((char *)obj + m->offset);\n"
            "    { long n_; for (n_ = 0; n_ < TP_MUT_SPIN_MAX\n"
            "                && *(PyObject *volatile *)((char *)obj + m->offset) == v; n_++) {\n"
            "          if ((n_ & 63) == 63) { TP_MUT_YIELD(); } } }\n"
            "    return Py_NewRef(v);\n")
    d = tmp_path / "rt"
    d.mkdir()
    (d / "tp_runtime.h").write_text(_with_mut_prelude(h.replace(good, racy)))
    so = cbuild.build(cgen.generate(result.module, path), "ftmod", tmp_path / "mut", runtime_dir=d)
    body = """
        cell = m.Cell((0, [0]), None)
        stop = False
        bad = []
        def writer():
            i = 0
            while not stop:
                m.seta(cell, (i, [i]))
                i += 1
        def reader():
            for _ in range(20000):
                v = m.geta(cell)
                if (type(v) is not tuple or len(v) != 2 or type(v[1]) is not list
                        or len(v[1]) != 1 or v[1][0] != v[0]):
                    bad.append(1)
                    break
        wt = threading.Thread(target=writer); wt.start()
        errs = run_threads([reader] * 3)
        stop = True
        wt.join()
        print(json.dumps({"bad": len(bad), "errs": len(errs)}))
    """
    assert run_child(result.extension, body) == {"bad": 0, "errs": 0}   # the real read is sound
    caught = False
    for _ in range(3):
        try:
            r = run_child(so, body, timeout=40)
        except (AssertionError, subprocess.TimeoutExpired):   # crashed or hung on a freed object: caught
            caught = True
            break
        if r["bad"] or r["errs"]:
            caught = True
            break
    assert caught, "the mutant (borrowed field read) was not caught"


@pytest.mark.race_mutant
def test_mutant_with_a_borrowed_read_of_a_fresh_object_is_caught(built, tmp_path):
    """#143 step 2, #193 (SPEC N-12): a real object the function has just allocated and never
    passed anywhere is still not thread-local on 3.15t, because another thread reaches it through
    gc.get_objects() and replaces its fields. Its field reads must take a strong reference too; the
    borrowed-read mutant of tp_field_get must be caught by this test.

    gc.get_objects() stops the world, so the compiled loop must reach a safepoint. A loop polls the
    eval breaker once per TP_POLL_INTERVAL chunks of TP_POLL_INTERVAL iterations (4096 * 4096 = 16.7M
    iterations by default), which is too rare to find an object in a short test. Both builds below
    (the real header and the mutant) therefore use TP_POLL_INTERVAL 32, a poll every 1024 iterations."""
    result, path, _ = built
    h = (cbuild.RUNTIME_DIR / "tp_runtime.h").read_text()
    good = "    return PyMember_GetOne((const char *)obj, m);\n"
    assert good in h
    racy = ("    PyObject *v = *(PyObject *volatile *)((char *)obj + m->offset);\n"
            "    for (volatile int i = 0; i < 200; i++) { }\n"
            "    return Py_NewRef(v);\n")
    frequent = h.replace("#define TP_POLL_INTERVAL 4096", "#define TP_POLL_INTERVAL 32")
    assert frequent != h
    c_text = cgen.generate(result.module, path)
    rt_real = tmp_path / "rt_real"
    rt_real.mkdir()
    (rt_real / "tp_runtime.h").write_text(frequent)
    real = cbuild.build(c_text, "ftmod", tmp_path / "real", runtime_dir=rt_real)
    rt_mut = tmp_path / "rt_mut"
    rt_mut.mkdir()
    (rt_mut / "tp_runtime.h").write_text(frequent.replace(good, racy))
    so = cbuild.build(c_text, "ftmod", tmp_path / "mut", runtime_dir=rt_mut)
    body = """
        import gc
        stop = False
        bad = []
        hits = [0]
        def ok(v):
            return (type(v) is tuple and len(v) == 2 and v[0] == "fresh"
                    and type(v[1]) is list and len(v[1]) == 1 and type(v[1][0]) is int)
        def scavenger():
            # gc.get_objects() stops the world; fresh() polls every 4096 loop iterations, so it can.
            # Once the Cell is found, keep replacing its field (and recycling the freed memory with
            # other shapes) for as long as fresh() is reading it.
            while not stop:
                for o in gc.get_objects():
                    if type(o) is m.Cell and type(o.a) is tuple and o.a and o.a[0] == "fresh":
                        hits[0] += 1
                        # fresh() holds two references (l_c, l_keep): write until it has returned
                        r0 = sys.getrefcount(o)
                        t_end = time.time() + 5
                        k = 0
                        while sys.getrefcount(o) > r0 - 2 and time.time() < t_end:
                            o.a = ("fresh", [k])
                            junk = [("x", k), {k: k}, [k, k], "s%d" % k]
                            k += 1
        def reader():
            for _ in range(2 * STRESS):
                v = m.fresh(("fresh", [0]), NITER)
                if not ok(v):
                    bad.append(1)
        st = threading.Thread(target=scavenger); st.start()
        errs = run_threads([reader] * 3)
        stop = True
        st.join()
        print(json.dumps({"bad": len(bad), "errs": len(errs), "found": hits[0] > 0}))
    """
    r = run_child(real, body.replace("NITER", "20_000_000"))
    assert r == {"bad": 0, "errs": 0, "found": True}, r   # the real read is sound, and the object was reachable
    caught = False
    found = []                  # per attempt: did the scavenger reach a fresh Cell at all
    # The race needs the scavenger to find the Cell while fresh() still reads it. Five attempts of
    # 300_000 iterations missed on a macOS runner (the CI run on 78c88cb7) and once on
    # windows (run 43574258267), so later attempts give each call a longer window.
    for niter in ("300_000",) * 4 + ("2_000_000",) * 4 + ("20_000_000",) * 2:
        try:                    # a crash on a freed object counts as caught
            r = run_child(so, body.replace("NITER", niter), timeout=120)
        except (AssertionError, subprocess.TimeoutExpired):   # crashed or hung on a freed object: caught
            caught = True
            break
        found.append(r["found"])
        if r["bad"] or r["errs"]:
            caught = True
            break
    # found all False: the race never had a chance (the object was not reached); found mostly True and
    # still not caught: the check itself no longer sees the borrowed read
    assert caught, f"the mutant (borrowed read of a fresh real object) was not caught; Cell found per attempt: {found}"


# --- ThreadSanitizer (best effort) --------------------------------------------------------------------
# The interpreter is not instrumented, so TSan sees races between two accesses made by generated C or
# the header (the epoch, the class state) but NOT a missing list lock (the list is written by CPython).

TSAN_SCRIPT = """
cell = m.Cell(1, 2)
stop = False
def hammer():
    while not stop:
        c = m.mk(1, 2); m.geta(cell); m.seta(cell, 5); m.vpick(c, cell); m.fresh(c, 3)
ht = threading.Thread(target=lambda: run_threads([hammer] * 3)); ht.start()
orig = m.Cell
for i in range(300):
    m.Cell = m.Twin if i % 2 == 0 else orig
    type(m.mk(1, 2))
    m.Cell.counter = i
stop = True; ht.join()
shared = [float(i) for i in range(500)]
run_threads([(lambda: [m.rotate(shared) for _ in range(50)]) for _ in range(4)])
run_threads([(lambda: [m.fill(shared, 1.0) or m.total(shared, 2) for _ in range(50)]) for _ in range(4)])
run_threads([(lambda: [m.usek(1.5) for _ in range(100)]) for _ in range(4)])
print("TSAN-RUN-DONE")
"""


def _tsan_launcher(tmp: Path) -> Path | None:
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return None
    cc = (sysconfig.get_config_var("CC") or "cc").split()
    lc, launcher = tmp / "tsan_launcher.c", tmp / "tsan_python"
    lc.write_text("#include <Python.h>\nint main(int argc, char **argv) { return Py_BytesMain(argc, argv); }\n")
    libdir = sysconfig.get_config_var("LIBDIR")
    link = subprocess.run(cc + ["-fsanitize=thread", "-g", f"-I{sysconfig.get_paths()['include']}", str(lc),
                                f"-L{libdir}", f"-lpython{sysconfig.get_config_var('LDVERSION')}",
                                f"-Wl,-rpath,{libdir}", "-o", str(launcher)],
                          capture_output=True, text=True)
    return launcher if link.returncode == 0 else None


def _access_is_ours(block: str) -> bool:
    """A report counts when one of its two racing accesses was made by the extension itself: the
    first stack frame of that access outside the sanitizer runtime is in `ftmod` (generated C or the
    header). A race whose accesses are inside libpython (seen on Linux CI: two `PyUnicode_FromString`
    memcpys into memory the uninstrumented allocator had handed from one thread to another) is not
    about this extension, even when an extension frame calls it further up.

    A report where one access is mimalloc initialising a fresh block (`_mi_malloc*` memset) is not
    ours either: the extension's earlier read hit memory a thread later freed (an exited thread's
    `PyThreadState`, read by `tp_traced`), and the free and the reuse both happen inside the
    uninstrumented allocator, so TSan cannot see that they are ordered (seen on Linux CI). The same
    holds when the reused block is filled by libpython's `new_threadstate` (a memcpy of the template
    thread state into the block an exited thread's state was freed from, seen on Linux CI)."""
    firsts = []
    for part in block.split("\n\n")[:2]:
        frames = [ln for ln in part.splitlines() if ln.strip().startswith("#")]
        firsts.append(next((f for f in frames if "libtsan" not in f and "sanitizer_common" not in f), ""))
    if any(" _mi_malloc" in f or " _mi_page_malloc" in f or " new_threadstate " in f for f in firsts):
        return False
    return any("ftmod" in f for f in firsts)


def _tsan_reports(built, tmp: Path, launcher: Path, rt: Path | None) -> tuple[int, bool]:
    result, path, _ = built
    flags = list(cbuild.DEFAULT_FLAGS) + ["-O1", "-g", "-fno-omit-frame-pointer", "-fsanitize=thread"]
    so = cbuild.build(cgen.generate(result.module, path), "ftmod", tmp / ("so-" + (rt.parent.name if rt else "real")),
                      runtime_dir=rt, flags=flags)
    env = dict(os.environ, PYTHONHOME=sys.base_prefix,
               TSAN_OPTIONS="halt_on_error=0:report_signal_unsafe=0:history_size=4")
    env.pop("PYTHON_GIL", None)
    env.pop("DYLD_INSERT_LIBRARIES", None)
    run = subprocess.run([str(launcher), "-c", LOADER + textwrap.dedent(TSAN_SCRIPT), str(so), "1"],
                         capture_output=True, text=True, env=env, timeout=600)
    out = run.stdout + run.stderr
    # The interpreter is not instrumented, so TSan also reports races between two accesses inside
    # CPython itself (seen on Linux CI). Count only reports with a frame of the extension or the
    # header: those are the accesses this test is about.
    blocks = out.split("WARNING: ThreadSanitizer")[1:]
    ours = [b for b in blocks if _access_is_ours(b)]
    _tsan_reports.first = ("WARNING: ThreadSanitizer" + ours[0])[:4000] if ours else ""
    return len(ours), "TSAN-RUN-DONE" in out


@pytest.fixture(scope="module")
def tsan_launcher(tmp_path_factory):
    d = tmp_path_factory.mktemp("tsan")
    launcher = _tsan_launcher(d)
    if launcher is None:
        pytest.skip("cannot link a ThreadSanitizer launcher on this host")
    return d, launcher


def test_threadsanitizer_reports_nothing_on_the_extension(built, tsan_launcher):
    d, launcher = tsan_launcher
    reports, done = _tsan_reports(built, d, launcher, None)
    assert done and reports == 0, \
        f"{reports} ThreadSanitizer report(s) (done={done}); first:\n{_tsan_reports.first}"


@pytest.mark.race_mutant
def test_threadsanitizer_sees_a_plain_epoch(built, tsan_launcher):
    """The check can fail: with the epoch back to plain loads and increments TSan reports the race
    between the watcher callback and the readers."""
    d, launcher = tsan_launcher
    rt = _racy_runtime(d / "racy", drop_dict_lock=True, plain_epoch=True)
    reports, done = _tsan_reports(built, d, launcher, rt)
    assert done and reports > 0
