"""Parameter intervals of the AOT mode's sound re-proof (#443, design typedpython-aot.md 5.1; agent proposal, not
owner-confirmed).

In an executable (a whole program) the interval of an int parameter of a module-level function is the join of the
intervals of the arguments at every `Call` of it (`verify.sound_proofs(closed=True)`), and an int `+ - *` or unary
minus the front end did not mark is machine arithmetic when the re-proof proves it under those intervals
(`aot/rep.py` `promoted`).

Two kinds of test:

- what becomes machine arithmetic: the generated C of the function is read (no `tpa_int` in it);
- what must not: every program here is also run and compared with CPython (stdout, exit status), with values
  chosen so that an interval trusted wrongly gives a wrong number (a wrapped int64) and not a crash. The cases are
  the ways a parameter can receive a value its call sites' intervals do not cover: a second call site, a call site
  that passes an unbounded value, a parameter the body rebinds, recursion that grows, a method, a tuple-returning
  call, and a library, where an export is entered from outside.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from typedpython import aot, cbuild, frontend, verify
from typedpython.aot import cc, rep


def _need_cc() -> None:
    if sys.version_info < (3, 14):
        pytest.skip("the AOT runtime carries the exception messages of CPython 3.14 and later")
    if not (cc.RUNTIME_DIR / "tp_aot.h").is_file():
        pytest.skip("tp_aot.h does not exist")
    try:
        if cbuild._is_msvc():
            cbuild.msvc_env()
        elif shutil.which(cbuild.compiler()[0]) is None:
            pytest.skip("no C compiler on PATH")
    except Exception as e:
        pytest.skip(f"no C compiler: {e}")


def build_and_compare(tmp_path: Path, source: str, argv_cases: list[list[str]]) -> str:
    """Build `source`, run it and CPython on every argument list, compare, and return the generated C."""
    _need_cc()
    src = tmp_path / "prog.py"
    src.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    exe = tmp_path / ("prog.exe" if sys.platform == "win32" else "prog")
    c_file = tmp_path / "prog.c"
    built = aot.build(src, exe, emit_c=c_file)
    for args in argv_cases:
        py = subprocess.run([sys.executable, str(src), *args], capture_output=True, text=True)
        nat = subprocess.run([str(built), *args], capture_output=True, text=True)
        assert nat.returncode == py.returncode, f"args={args}: rc {nat.returncode} != {py.returncode}\n{nat.stderr}"
        assert nat.stdout == py.stdout, f"args={args}: stdout\nAOT: {nat.stdout!r}\nPY : {py.stdout!r}"
    return c_file.read_text(encoding="utf-8")


def body(c_text: str, name: str) -> str:
    """The generated C function of the Python function `name`."""
    m = re.search(rf"^static int tpf_{re.escape(name)}\([^;]*?\)\n\{{\n.*?^\}}\n", c_text, re.M | re.S)
    assert m is not None, f"no generated function for {name}"
    return m.group(0)


def tagged(c_text: str, name: str) -> bool:
    return "tpa_int" in body(c_text, name)


SPECTRAL = """
    import sys

    def eval_a(i: int, j: int) -> int:
        return (i + j) * (i + j + 1) // 2 + i + 1

    def row(n: int, i: int) -> int:
        s: int = 0
        for j in range(n):
            s = s + eval_a(i, j) % 7
        return s

    def table(n: int) -> int:
        t: int = 0
        for i in range(n):
            t = t + row(n, i) % 1000
        return t

    if __name__ == "__main__":
        print(table(N))
"""


def test_a_constant_bound_reaches_the_arithmetic_two_calls_down(tmp_path):
    c = build_and_compare(tmp_path, SPECTRAL.replace("table(N)", "table(300)"), [[]])
    assert not tagged(c, "eval_a"), body(c, "eval_a")
    assert "tpa_pmul_i64" in body(c, "eval_a")


def test_a_bound_read_from_the_command_line_keeps_the_arithmetic_exact(tmp_path):
    """`n` is any integer here, so nothing below it has an interval: the program is as it was, and exact."""
    c = build_and_compare(tmp_path, SPECTRAL.replace("table(N)", "table(int(sys.argv[1]))"), [["0"], ["1"], ["40"]])
    assert tagged(c, "eval_a")


def test_a_second_call_site_with_a_large_value_widens_the_interval(tmp_path):
    """`sq(3)` alone would prove `x * x`; `sq(4000000000)` (its square is beyond int64) must not be wrapped."""
    c = build_and_compare(tmp_path, """
        def sq(x: int) -> int:
            return x * x

        if __name__ == "__main__":
            print(sq(3))
            print(sq(4000000000))
            print(sq(-3037000500))
    """, [[]])
    assert tagged(c, "sq")


def test_one_unbounded_call_site_is_enough(tmp_path):
    c = build_and_compare(tmp_path, """
        import sys

        def sq(x: int) -> int:
            return x * x

        if __name__ == "__main__":
            print(sq(3))
            print(sq(int(sys.argv[1])))
    """, [["5"], ["4000000000"], ["-9223372036854775809"], ["123456789012345678901234567890"]])
    assert tagged(c, "sq")


def test_the_edge_of_int64_is_not_inside(tmp_path):
    """The largest argument for which `x + 1` still fits is 2**63 - 2: one more and it is a big integer."""
    (tmp_path / "a").mkdir()
    fits = build_and_compare(tmp_path / "a", """
        def inc(x: int) -> int:
            return x + 1

        if __name__ == "__main__":
            print(inc(9223372036854775806))
    """, [[]])
    assert not tagged(fits, "inc")
    (tmp_path / "b").mkdir()
    over = build_and_compare(tmp_path / "b", """
        def inc(x: int) -> int:
            return x + 1

        def dec(x: int) -> int:
            return x - 1

        def neg(x: int) -> int:
            return -x

        if __name__ == "__main__":
            print(inc(9223372036854775807))
            print(dec(-9223372036854775807 - 1))
            print(neg(-9223372036854775807 - 1))
    """, [[]])
    assert tagged(over, "inc") and tagged(over, "dec") and tagged(over, "neg")


def test_a_parameter_the_body_rebinds_has_no_interval_from_its_callers(tmp_path):
    c = build_and_compare(tmp_path, """
        def grow(x: int, k: int) -> int:
            for _ in range(k):
                x = x * x
            return x + 1

        def step(x: int) -> int:
            x = x * 3000000000
            return x * 4

        if __name__ == "__main__":
            print(grow(3, 7))
            print(step(1000000000))
    """, [[]])
    assert tagged(c, "grow") and tagged(c, "step")


def test_recursion_that_grows_is_not_bounded_by_the_first_call(tmp_path):
    c = build_and_compare(tmp_path, """
        def up(x: int, d: int) -> int:
            if d == 0:
                return x * x
            return up(x * 1000, d - 1)

        def down(n: int) -> int:
            if n <= 0:
                return 0
            return n * n + down(n - 1)

        if __name__ == "__main__":
            print(up(7, 9))
            print(down(50))
    """, [[]])
    assert tagged(c, "up")


def test_a_recursive_parameter_is_not_narrowed(tmp_path):
    """What this does not find: `tri(60)` and `tri(n - 1)` under `n > 0` keep `n` inside [0, 60], but each pass only
    removes one from the upper bound it started from (the passes go down from "any int64", they do not climb from
    the first call), so `n * 2` is not proved. Exact, and slower than it could be."""
    c = build_and_compare(tmp_path, """
        def tri(n: int) -> int:
            if n <= 0:
                return 0
            return n * 2 + tri(n - 1) % 5

        if __name__ == "__main__":
            print(tri(60))
    """, [[]])
    assert "tpa_pmul_i64" not in body(c, "tri")


def test_a_method_keeps_the_int64_range(tmp_path):
    """A method is entered by dispatch and by `New`: its parameters are left as they were (no interval)."""
    build_and_compare(tmp_path, """
        class Acc:
            __slots__ = ("total",)
            total: int

            def __init__(self, start: int) -> None:
                self.total = start

            def add(self, x: int) -> int:
                self.total = self.total + x * x
                return self.total

        def run(a: Acc, x: int) -> int:
            return a.add(x)

        if __name__ == "__main__":
            acc: Acc = Acc(1)
            print(run(acc, 3))
            print(run(acc, 4000000000))
            print(acc.add(-3037000500))
    """, [[]])


def test_a_tuple_returning_call_is_a_call_site_too(tmp_path):
    c = build_and_compare(tmp_path, """
        def both(x: int) -> tuple[int, int]:
            return x * x, x + 1

        if __name__ == "__main__":
            a, b = both(5)
            print(a, b)
            c, d = both(4000000000)
            print(c, d)
    """, [[]])
    assert tagged(c, "both")


def test_a_guarded_value_read_from_the_command_line_stays_tagged(tmp_path):
    """What this does not find: at the call `n` is inside [0, 1000), and the re-proof knows it, but `n` is a TAGGED
    name (it holds whatever the command line gave), so the parameter it is passed to is TAGGED too, and a TAGGED
    operand makes the operation TAGGED whatever its interval (`aot/rep.py`: a name has one representation). Exact;
    design 5.1 (2) is the proposal for this case."""
    c = build_and_compare(tmp_path, """
        import sys

        def sq(x: int) -> int:
            return x * x

        if __name__ == "__main__":
            n: int = int(sys.argv[1])
            if 0 <= n and n < 1000:
                print(sq(n))
            else:
                print(n * n)
    """, [["0"], ["999"], ["1000"], ["-5"], ["123456789012345678901234567890"]])
    assert tagged(c, "sq")


def test_the_inference_without_the_whole_program_is_what_it_was(tmp_path):
    """`rep.infer` without `closed` (a library's functions, and every caller that does not say): no parameter
    interval, so the arithmetic of a callee with RAW parameters is not proved."""
    path = tmp_path / "prog.py"
    path.write_text(textwrap.dedent(SPECTRAL.replace("table(N)", "table(300)")).lstrip(), encoding="utf-8")
    proved, _ = verify.verify(frontend.lower(path, aot=True), aot=True)
    [eval_a] = [f for f in proved.functions if f.name == "eval_a"]
    ret = eval_a.body[-1].value
    assert rep.infer(proved).of("eval_a", ret) == rep.TAGGED
    assert rep.infer(proved, closed=True).of("eval_a", ret) == rep.RAW
    assert rep.infer(proved, strict=True, closed=True).promoted(ret) is False
