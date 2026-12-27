"""#587 Work 1: the real-time check of the default mode (red first; agent proposal, not owner-confirmed).

In the default mode a compiled function runs inside CPython, so besides what the AOT check refuses, a function marked
`@realtime` (and every compiled function it calls) must not create a CPython object: no box, no tuple, no object
arithmetic, no instance of a compiled class (a CPython heap object), no interpreter call. The marked function itself
must be compiled: one the front end, the verifier or the cost rule leaves interpreted is refused with the reason.
A violation fails the build (`pipeline.CompileError`) before any C is generated, naming the line and the marked function.
"""
import textwrap
from pathlib import Path

import pytest

from typedpython import pipeline

HEAD = "from typedpython import realtime\n\n\n"


def build(tmp_path: Path, src: str, **kw):
    p = tmp_path / "rt.py"
    p.write_text(HEAD + textwrap.dedent(src))
    return pipeline.compile_module(p, tmp_path / "out", **kw)


def refused(tmp_path: Path, src: str) -> str:
    with pytest.raises(pipeline.CompileError) as e:
        build(tmp_path, src)
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())   # refused before any C
    return str(e.value)


def test_a_float_loop_is_accepted_and_compiled(tmp_path):
    r = build(tmp_path, '''
        @compiled
        @realtime
        def step(n: int, dt: float) -> float:
            x = 0.0
            v = 1.0
            for i in range(n):
                v = v - x * dt
                x = x + v * dt
            return x
    ''')
    assert {f.name for f in r.module.functions} == {"step"} and r.extension is not None, r.skipped


def test_a_new_list_is_refused_at_its_line(tmp_path):
    msg = refused(tmp_path, '''
        @compiled
        @realtime
        def step(n: int) -> float:
            xs = [0.0] * n
            return xs[0]
    ''')
    assert "rt.py:8:" in msg and "`step` is marked @realtime" in msg and "a new list" in msg, msg


def test_a_tuple_is_refused_as_a_cpython_object(tmp_path):
    msg = refused(tmp_path, '''
        @compiled
        @realtime
        def step(a: int, b: int) -> tuple[int, int]:
            return (a, b)
    ''')
    assert "rt.py:8:" in msg and "CPython object" in msg, msg


def test_a_call_to_an_interpreted_function_is_refused(tmp_path):
    msg = refused(tmp_path, '''
        def helper(x: int) -> int:
            return x


        @compiled
        @realtime
        def step(n: int) -> int:
            helper(n)
            return n
    ''')
    assert "rt.py:12:" in msg and "through the interpreter" in msg, msg


def test_a_violation_in_a_compiled_callee_names_both(tmp_path):
    msg = refused(tmp_path, '''
        @compiled
        def fill(n: int) -> float:
            xs = [1.0] * n
            return xs[0]


        @compiled
        @realtime
        def step(n: int) -> float:
            return fill(n) + 1.0
    ''')
    assert "rt.py:7:" in msg and "`step` is marked @realtime" in msg and "in `fill`, which it calls," in msg, msg


def test_an_instance_of_a_compiled_class_is_refused(tmp_path):
    msg = refused(tmp_path, '''
        @compiled
        class P:
            __slots__ = ("x",)
            x: float

            def __init__(self, x: float) -> None:
                self.x = x


        @compiled
        @realtime
        def step(x: float) -> float:
            p = P(x)
            return x
    ''')
    assert "rt.py:17:" in msg and "`P`" in msg and "CPython object" in msg, msg


def test_a_marked_function_left_interpreted_is_refused_with_the_reason(tmp_path):
    msg = refused(tmp_path, '''
        @realtime
        def step(n: int) -> int:
            return n + 1


        @compiled
        def other(n: int) -> int:
            return n * 2
    ''')
    assert "rt.py:6:" in msg and "`step` is marked @realtime" in msg and "not compiled" in msg, msg


def test_a_module_without_the_marker_is_unchanged(tmp_path):
    r = build(tmp_path, '''
        @compiled
        def step(n: int) -> tuple[int, int]:
            return (n, n)
    ''', cost_rule=False)
    assert r.extension is not None


def test_an_i64_op_that_can_overflow_is_refused(tmp_path):
    msg = refused(tmp_path, '''
        @compiled
        @realtime
        def step(a: int, b: int) -> int:
            return a * b
    ''')
    assert "rt.py:8:" in msg and "`step` is marked @realtime" in msg, msg
    assert "integer overflow" in msg and "interpreter" in msg, msg


def test_an_i64_overflow_in_a_compiled_callee_is_refused(tmp_path):
    msg = refused(tmp_path, '''
        @compiled
        def scale(a: int) -> int:
            return -a


        @compiled
        @realtime
        def step(a: int) -> int:
            return scale(a)
    ''')
    assert "rt.py:7:" in msg and "in `scale`, which it calls," in msg and "integer overflow" in msg, msg


def test_an_unmarked_function_keeps_its_overflow_deopt(tmp_path):
    r = build(tmp_path, '''
        @compiled
        def step(a: int, b: int) -> int:
            return a * b
    ''', cost_rule=False)
    assert r.extension is not None and r.module.functions[0].may_deopt
