"""The cost policy (cost.py, #150, #707): a function that is slower compiled than interpreted stays interpreted.

One that only compiled functions gain from is compiled for them, and its name stays the Python function. The numbers behind
the rule are measured by benchmarks/typedpython/cost_policy.py; these tests hold the decisions that follow from them.
`pipeline.compile_module(..., cost_rule=False)` is the test-only opt-out.
"""
from __future__ import annotations

import sys
import textwrap
import types

import pytest

from conftest import decorate_compiled
from typedpython import cost, pipeline

OBJECT_ONLY = decorate_compiled(textwrap.dedent('''
    def copy_words(src: list[str], dst: list[str]) -> str:
        w: str = ""
        for x in src:
            w = x + w
            dst.append(w)
        return w
'''))

INT_LOOP = decorate_compiled(textwrap.dedent('''
    def word_of(word_id: int) -> str:
        x: int = word_id + 17576
        w: str = ""
        while x > 0:
            w = chr(97 + x % 26) + w
            x //= 26
        return w
'''))


def build(tmp_path, source, **kw):
    path = tmp_path / "m.py"
    path.write_text(source)
    return pipeline.compile_module(path, tmp_path / "out", **kw)


def names(result):
    return {f.name for f in result.module.functions}


def test_an_object_only_loop_stays_interpreted_with_the_reason(tmp_path):
    r = build(tmp_path, OBJECT_ONLY)
    assert names(r) == set() and r.extension is None
    assert "slower than the interpreter" in r.skipped["copy_words"]
    assert r.skipped["copy_words"].startswith("policy/cost: only object operations in its loops")
    assert [d.rule for d in r.diagnostics] == ["policy/cost"]


def test_an_int_loop_is_native_work_and_compiles(tmp_path):
    # the function that #150 had to leave interpreted (wordfreq's word_of): its `x > 0`, `x % 26`
    # and `x //= 26` are INT operations now (SPEC N-13)
    r = build(tmp_path, INT_LOOP)
    assert names(r) == {"word_of"} and r.extension is not None, r.skipped
    assert not [d for d in r.diagnostics if d.rule == "policy/cost"]


def test_the_opt_out_compiles_the_same_function(tmp_path):
    r = build(tmp_path, OBJECT_ONLY, cost_rule=False)
    assert names(r) == {"copy_words"} and r.extension is not None


MIXED = decorate_compiled(textwrap.dedent('''
    def mixed(n: int, xs: list[str]) -> float:
        total: float = 0.0
        for i in range(n):
            total += 1.5 * 2.0
            xs.append("a")
        return total


    def sq(k: int) -> int:
        return k * k


    def pure_no_loop(a: float, b: float) -> float:
        return a * b + 1.0


    def object_loop_with_native_op_outside(n: int, xs: list[str], ys: list[str]) -> float:
        total: float = 1.0 + 2.0
        for x in xs:
            ys.append(x)
        return total


    def int_counter_loop(n: int, xs: list[str]) -> float:
        total: float = 1.0 + 2.0
        i: int = 0
        while i < n:
            xs.append("a")
            i += 1
        return total


    def native_loop_inside_object_loop(rows: list[list[str]]) -> float:
        total: float = 0.0
        for row in rows:
            for k in range(3):
                total += 0.5 * 2.0
        return total
'''))


def test_one_native_loop_with_object_operations_compiles(tmp_path):
    r = build(tmp_path, MIXED)
    assert names(r) == {"mixed", "native_loop_inside_object_loop", "int_counter_loop"}, r.skipped
    assert "object_loop_with_native_op_outside" in r.skipped          # the native op is outside the loop


def test_a_caller_of_a_rejected_function_is_rejected_too(tmp_path):
    # unit level: the propagation over direct Calls
    from typedpython import frontend, ir, verify
    src = tmp_path / "p.py"
    src.write_text(OBJECT_ONLY)
    proved, diags = verify.verify(frontend.lower(src))
    assert [f.name for f in proved.functions] == ["copy_words"]
    word = proved.functions[0]
    caller = ir.Function(name="c", params=(), returns=ir.Type.NONE, locals={}, pure=False,
                         may_deopt=False, source_line=1,
                         body=(ir.ForRange("i", ir.Const(ir.Type.I64, 0), ir.Const(ir.Type.I64, 3),
                                           ir.Const(ir.Type.I64, 1),
                                           (ir.ExprStmt(ir.Call(ir.Type.NONE, "copy_words", ())),)),))
    module = ir.Module("p", (word, caller))
    out, diags = cost.apply(module, [])
    assert out.functions == ()                       # `c` has no native op (an empty-arg Call is not one)
    assert "copy_words" in out.skipped and "c" in out.skipped


def test_the_rule_is_what_keeps_it_interpreted(tmp_path, monkeypatch):
    """Mutation: with a boundary that costs nothing and gains instead, the first test above must fail."""
    monkeypatch.setattr(cost, "BOUNDARY", 10_000)
    with pytest.raises(AssertionError):
        test_an_object_only_loop_stays_interpreted_with_the_reason(tmp_path)


SMALL = decorate_compiled(textwrap.dedent('''
    import math


    def one(x: float, y: float) -> float:
        return x * y


    def none(x: object) -> bool:
        return x is None


    def label(n: int, name: str) -> str:
        return f"{name}:{n + 1}"


    def at(xs: list[float], i: int) -> float:
        return xs[i] * 2.0 + xs[0] * 3.0 + xs[1] * 4.0 - xs[2] * 5.0


    def many(x: float, y: float) -> float:
        return x * y + x * 2.0 - y * 3.0 + x * x - y * y


    def looped(n: int) -> float:
        t = 0.0
        for i in range(n):
            t += 0.5
        return t


    def fib(n: int) -> int:
        if n < 2:
            return n
        return fib(n - 1) + fib(n - 2)


    def rounded(x: float) -> float:
        return round(x, 2)
'''))


def test_a_small_function_nothing_compiled_calls_stays_interpreted(tmp_path):
    r = build(tmp_path, SMALL)
    assert names(r) == {"many", "looped", "fib"}, r.skipped
    for name in ("one", "none", "label", "rounded"):
        assert r.skipped[name].startswith("policy/cost: slower compiled than interpreted"), r.skipped[name]
    m = pipeline.load(r)
    assert isinstance(m.one, types.FunctionType) and m.one(2.0, 3.0) == 6.0
    assert isinstance(m.many, types.BuiltinFunctionType)


def test_a_list_copied_for_a_few_elements_is_never_worth_it(tmp_path):
    r = build(tmp_path, SMALL)
    assert "at" in r.skipped            # whatever its arithmetic gains: a list of 1000 is copied first
    assert names(build(tmp_path, SMALL, cost_rule=False)) >= {"at", "one", "none", "label", "rounded"}


@pytest.mark.parametrize("mark", ["@compiled(parallel=True)", "@compiled(fastmath=True)"])
def test_a_mark_that_asks_for_the_c_is_followed(tmp_path, mark):
    r = build(tmp_path, SMALL.replace("@compiled\ndef one", f"{mark}\ndef one"))
    assert "one" in names(r), r.skipped
    assert isinstance(pipeline.load(r).one, types.BuiltinFunctionType)


HELPER = decorate_compiled(textwrap.dedent('''
    def next_state(s: int) -> int:
        return s - 5 + 3


    def twice(s: int) -> int:
        return next_state(next_state(s))


    def run(n: int) -> int:
        s = 12345
        for i in range(n):
            s = next_state(s)
        return s
'''))


def test_a_helper_is_compiled_for_its_compiled_callers_and_stays_a_python_function(tmp_path):
    r = build(tmp_path, HELPER)
    assert "next_state" in names(r) and "next_state" not in r.skipped
    assert {f.name for f in r.module.functions if not f.exported} == {"next_state"}, r.module.functions
    assert [d.function for d in r.diagnostics if d.message == cost.INTERNAL] == ["next_state"]
    m = pipeline.load(r)
    assert type(m.next_state) is types.FunctionType and m.next_state is m.__typedpython_interpreted__["next_state"]
    ns: dict = {}
    exec(compile("import builtins\n" + HELPER, "h", "exec"), ns)
    assert [m.run(k) for k in (0, 1, 50)] == [ns["run"](k) for k in (0, 1, 50)]
    # the compiled caller does not enter the Python function: its C is called, except while a tool listens on it (#708)
    seen: list[str] = []
    mon = sys.monitoring
    mon.use_tool_id(4, "t")
    try:
        mon.register_callback(4, mon.events.PY_START, lambda c, o: seen.append(c.co_name))
        mon.set_local_events(4, m.next_state.__code__, mon.events.PY_START)
        m.next_state(1)
        assert seen == ["next_state"]
        m.run(5)
        assert seen == ["next_state"] * 6 and m.__typedpython_deopts__ == 1
        mon.set_local_events(4, m.next_state.__code__, 0)
        m.run(5)
        assert seen == ["next_state"] * 6 and m.__typedpython_deopts__ == 1
    finally:
        mon.set_local_events(4, m.next_state.__code__, 0)
        mon.free_tool_id(4)


def test_a_helper_past_i64_answers_as_cpython_does(tmp_path):
    source = decorate_compiled(textwrap.dedent('''
        def sq(k: int) -> int:
            return k * k


        def total(n: int, k: int) -> int:
            t = 0
            for i in range(n):
                t = t + sq(k)
            return t
    '''))
    r = build(tmp_path, source)
    assert {f.name for f in r.module.functions if not f.exported} == {"sq"}, r.skipped
    m = pipeline.load(r)
    for k in (3, 2**31, 2**40, -2**63):
        assert m.total(3, k) == 3 * k * k and m.sq(k) == k * k


def test_a_project_reuses_a_module_with_a_helper(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    (root / "h.py").write_text(HELPER)
    first = pipeline.compile_project([root / "h.py"], root, tmp_path / "cache").modules[0]
    second = pipeline.compile_project([root / "h.py"], root, tmp_path / "cache").modules[0]
    assert (first.status, second.status, second.kind) == ("rebuilt", "reused", "compiled")


KEPT = HELPER + decorate_compiled(textwrap.dedent('''


    def by_name(s: int) -> object:
        return globals()["next_state"](s)
''')).replace("@compiled\ndef by_name", "def by_name")


def _outcome(f, *args, **kwargs):
    try:
        value = f(*args, **kwargs)
        return type(value), value
    except Exception as error:
        return type(error), str(error)


def _events(f, *args):
    events = []

    def tracer(frame, event, _arg):
        events.append((frame.f_code.co_name, event))
        return tracer
    sys.settrace(tracer)
    try:
        f(*args)
    finally:
        sys.settrace(None)
    return events


def test_a_kept_python_function_acts_as_the_exported_c_and_as_cpython(tmp_path):
    """Leader's condition (#707): results, exceptions, tracing and monkeypatching are the same whether the module's name is
    the compiled function (the rule off) or the Python one (the rule on)."""
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    on = pipeline.load(build(tmp_path / "on", KEPT))
    off = pipeline.load(build(tmp_path / "off", KEPT, cost_rule=False))
    ref: dict = {"__name__": "m"}
    exec(compile(KEPT, "m", "exec"), ref)
    assert (type(on.next_state), type(off.next_state)) == (types.FunctionType, types.BuiltinFunctionType)
    for args, kwargs in [((3,), {}), ((2**70,), {}), ((True,), {}), ((1.5,), {}), (("x",), {}), ((), {}), ((1, 2), {}),
                         ((), {"s": 3}), ((), {"t": 3})]:
        want = _outcome(ref["next_state"], *args, **kwargs)
        assert _outcome(on.next_state, *args, **kwargs) == want == _outcome(off.next_state, *args, **kwargs), (args, kwargs)
    for name, arg in (("next_state", 3), ("run", 2), ("by_name", 3)):
        want = _events(ref[name], arg)
        assert _events(getattr(on, name), arg) == want == _events(getattr(off, name), arg), name
    before = on.run(3)
    for m in (on, off):
        m.next_state = lambda s: 7
        assert m.by_name(3) == 7
        assert m.run(3) == before           # a compiled caller calls the C it was built with, as before #707


def test_modular_arithmetic_is_worth_the_call(tmp_path):
    """`a * b % m`, the step of a generator or a hash: its product is a two-digit int for the interpreter (lru_cache's
    next_state, 1.45 times as fast compiled)."""
    r = build(tmp_path, decorate_compiled("M: int = 2147483647\n\n\ndef step(s: int) -> int:\n    return (s * 48271) % M\n"))
    assert names(r) == {"step"} and isinstance(pipeline.load(r).step, types.BuiltinFunctionType), r.skipped
