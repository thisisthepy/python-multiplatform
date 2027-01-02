"""TypedPython AOT, tier S step 3c (PR-S3c, #443): `try` / `finally` and `try` / `except` / `else` / `finally`, and `sys.exit` as
a SystemExit that unwinds through the `finally` blocks (docs/design/typedpython-aot.md 4.3.3 "S3c as built"; agent
proposal, not owner-confirmed).

Every program is differential: built with the AOT mode and run beside the reference CPython on the same arguments; the
exit status, standard output (bytes) and the last line of standard error are compared (owner decision D4: no traceback
lines). The reference runs with `-W ignore::SyntaxWarning`: CPython 3.14 and later warn at compile time about a `return`,
`break` or `continue` that leaves a `finally` block (PEP 765); the AOT mode compiles those programs with CPython's
behaviour and writes no warning. Red before S3c: every program with a `finally` was refused (`aot/exception`).
"""
from __future__ import annotations

import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from test_aot_tier_s1 import _env, _last, _need_cc, _write
from typedpython import aot


def _py(src: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-W", "ignore::SyntaxWarning", str(src), *args], capture_output=True)


def _same(args: list[str], py: subprocess.CompletedProcess, nat: subprocess.CompletedProcess, what: str = "") -> None:
    assert nat.returncode == py.returncode, (what, args, nat.returncode, py.returncode, nat.stderr[-1500:], py.stderr[-1500:])
    assert nat.stdout == py.stdout, (what, args, nat.stdout[-2500:], py.stdout[-2500:])
    if py.returncode != 0:
        assert _last(nat.stderr) == _last(py.stderr), (what, args, nat.stderr[-1500:], py.stderr[-1500:])
    else:
        assert nat.stderr == py.stderr, (what, args, nat.stderr[-1500:], py.stderr[-1500:])


def _compare(tmp_path: Path, source: str, argv_cases: list[list[str]], name: str = "prog.py") -> Path:
    _need_cc()
    src = _write(tmp_path, source, name)
    exe = aot.build(src, tmp_path / (src.stem + "_bin"))
    for args in argv_cases:
        _same(args, _py(src, args), subprocess.run([str(exe), *args], capture_output=True, env=_env()))
    return src


def _refused(tmp_path: Path, source: str) -> set[str]:
    src = _write(tmp_path, source)
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    return {f.rule for f in raised.value.findings}


# --- control flow through finally ------------------------------------------------------------------------------------

def test_finally_runs_once_on_every_way_out(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        print("body", n)
        if n == 1:
            return 10
        if n == 2:
            raise ValueError("two")
        if n == 3:
            return 1 // (n - 3)
        if n == 4:
            x = [1, 2]
            return x[n]
    finally:
        print("fin", n)
    return 99


def main() -> None:
    n = int(sys.argv[1])
    print(f(n))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(6)])


def test_except_else_finally_order(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    r = 0
    try:
        print("body")
        if n == 0:
            raise ValueError("v")
        if n == 1:
            raise KeyError("k")
        if n == 2:
            return 5
    except ValueError as e:
        print("handler", e)
        r = 1
    else:
        print("else")
        r = 2
        if n == 3:
            raise RuntimeError("from else")
    finally:
        print("finally", r)
    print("after", r)
    return r


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(5)])


def test_return_in_finally_swallows_the_pending_exception(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        if n == 0:
            raise ValueError("lost")
        if n == 1:
            return 1
        return 2
    finally:
        if n != 3:
            return 100 + n


def g(n: int) -> str:
    try:
        if n == 0:
            raise ValueError("lost")
        return "body" + str(n)
    finally:
        if n == 1:
            return "finally"


def main() -> None:
    n = int(sys.argv[1])
    print(f(n), g(n))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(4)])


def test_an_exception_in_finally_replaces_the_pending_one(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        if n % 2 == 0:
            raise ValueError("first")
        return 1
    finally:
        if n > 1:
            raise KeyError("second")
        print("fin", n)


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(4)])


def test_nested_finally_runs_inside_out(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        try:
            try:
                print("deep", n)
                if n == 0:
                    raise ValueError("a")
                if n == 1:
                    return 1
                if n == 2:
                    raise IndexError("b")
            finally:
                print("f1")
        except ValueError as e:
            print("h", e)
        finally:
            print("f2")
            if n == 3:
                raise OverflowError("c")
    finally:
        print("f3")
    return 7


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(5)])


def test_finally_in_loops_with_break_and_continue(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    total = 0
    for i in range(6):
        try:
            if i == 1:
                continue
            if i == n:
                break
            total += i
        finally:
            print("fin", i)
            total += 100
    return total


def g(n: int) -> int:
    total = 0
    i = 0
    while i < 10:
        i += 1
        for j in range(3):
            try:
                try:
                    if j == 1:
                        continue
                    if i == n:
                        break
                    total += 1
                finally:
                    print("inner", i, j)
                    if i == 7 and j == 2:
                        break
            finally:
                print("outer", i, j)
        if i == n:
            break
    return total


def h(n: int) -> int:
    k = 0
    while True:
        try:
            k += 1
            if k > n:
                return k
            try:
                continue
            finally:
                print("c", k)
        finally:
            print("w", k)


def main() -> None:
    n = int(sys.argv[1])
    print(f(n), g(n), h(n))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in (0, 1, 3, 5, 7, 9)])


def test_break_and_continue_in_finally_cancel_the_pending_action(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    out = 0
    for i in range(4):
        try:
            if i == n:
                raise ValueError("x")
            if i == 2:
                return -1
        finally:
            out += 1
            if i == 1:
                continue
            if i == 2:
                break
    return out


def g(n: int) -> int:
    for i in range(3):
        try:
            if i == n:
                raise KeyError("g")
        finally:
            if i == 2:
                break
    return 5


def main() -> None:
    n = int(sys.argv[1])
    print(f(n), g(n))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(5)])


def test_handlers_and_finally_inside_handlers(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        raise ValueError("outer " + str(n))
    except ValueError as e:
        print("h", e)
        try:
            if n == 0:
                raise KeyError("inner")
            print("no inner raise")
        except KeyError as e2:
            print("h2", e2)
        finally:
            print("fin inner")
            if n == 2:
                raise IndexError("fin")
        if n == 1:
            raise
        return 5
    finally:
        print("fin outer")
    return 6


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(4)])


def test_a_finally_that_catches_its_own_exception_keeps_the_pending_one(tmp_path: Path):
    """The pending exception waits in locals while the block raises and catches others."""
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        raise ValueError("pending " + str(n))
    finally:
        try:
            if n > 0:
                raise KeyError("inside")
        except KeyError as e:
            print("caught", e)
        try:
            x = [1]
            print(x[n])
        except IndexError:
            print("index")
    return 1


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(3)])


# --- return types through finally ------------------------------------------------------------------------------------

def test_return_values_of_every_kind_wait_for_the_finally(tmp_path: Path):
    _compare(tmp_path, """
import sys


class Box:
    v: int

    def __init__(self, v: int) -> None:
        self.v = v


def s(n: int) -> str:
    try:
        return "s" + str(n)
    finally:
        print("s fin")


def xs(n: int) -> list[int]:
    try:
        return [n, n + 1]
    finally:
        print("xs fin")


def ss(n: int) -> list[str]:
    try:
        return ["a", str(n)]
    finally:
        print("ss fin")


def d(n: int) -> dict[str, int]:
    try:
        return {"k": n}
    finally:
        print("d fin")


def b(n: int) -> Box:
    try:
        return Box(n)
    finally:
        print("b fin")


def fl(n: int) -> float:
    try:
        return n / 2
    finally:
        print("fl fin")


def big(n: int) -> int:
    try:
        return 10 ** 20 + n
    finally:
        print("big fin")


def over(n: int) -> str:
    try:
        return "first" + str(n)
    finally:
        if n == 1:
            return "second"


def boom(n: int) -> str:
    try:
        return "first" + str(n)
    finally:
        if n == 1:
            raise ValueError("replaced")


def main() -> None:
    n = int(sys.argv[1])
    bx = b(n)
    la = xs(n)
    lb = ss(n)
    ld = d(n)
    print(s(n), len(la), len(lb), len(ld), bx.v, fl(n), big(n), over(n))
    print(boom(n))


if __name__ == "__main__":
    main()
""", [["0"], ["1"], ["2"]])


def test_a_tuple_return_of_scalars_through_finally(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> tuple[float, bool]:
    try:
        return n / 4, n > 2
    finally:
        print("fin", n)


def main() -> None:
    a, b = f(int(sys.argv[1]))
    print(a, b)


if __name__ == "__main__":
    main()
""", [["3"]])


def test_a_tuple_with_a_str_returned_through_finally_is_refused(tmp_path: Path):
    rules = _refused(tmp_path, """
def f(n: int) -> tuple[int, str]:
    try:
        return n, "a"
    finally:
        print("fin")


def main() -> None:
    a, b = f(1)
    print(a, b)


if __name__ == "__main__":
    main()
""")
    assert "aot/finally-return" in rules, rules


# --- sys.exit as SystemExit ------------------------------------------------------------------------------------------

EXIT_PROG = """
import sys


def work(n: int) -> int:
    try:
        print("work", n)
        if n == 1:
            sys.exit(3)
        if n == 2:
            sys.exit()
        if n == 3:
            sys.exit(None)
        if n == 4:
            sys.exit("bye")
        if n == 5:
            sys.exit(True)
        if n == 6:
            sys.exit(256 + 9)
        if n == 7:
            sys.exit(-1)
        if n == 8:
            sys.exit(10 ** 20 + 5)
        if n == 9:
            raise SystemExit(4)
        if n == 10:
            raise SystemExit("raised")
        if n == 11:
            raise SystemExit
        return 1
    except ValueError:
        print("not this")
        return 2
    except Exception:
        print("not this either")
        return 3
    finally:
        print("work fin", n)


def middle(n: int) -> int:
    try:
        return work(n) + 1
    finally:
        print("middle fin", n)


def main() -> None:
    n = int(sys.argv[1])
    try:
        print("main", middle(n))
    finally:
        print("main fin")
    print("end")


if __name__ == "__main__":
    main()
"""


def test_sys_exit_unwinds_through_finally_with_cpythons_status(tmp_path: Path):
    _compare(tmp_path, EXIT_PROG, [[str(i)] for i in range(13)])


def test_sys_exit_in_a_finally_block_and_exit_replacing_an_exception(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        if n == 0:
            raise ValueError("pending")
        if n == 1:
            sys.exit(5)
        return 1
    finally:
        print("fin", n)
        if n == 0:
            sys.exit(6)
        if n == 2:
            return 9


def g(n: int) -> int:
    try:
        try:
            sys.exit(n)
        finally:
            print("inner")
            if n == 2:
                return 40
    finally:
        print("outer")
    return 0


def main() -> None:
    n = int(sys.argv[1])
    print(f(n))
    print(g(n))


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(4)])


def test_sys_exit_in_a_loop_and_through_a_handler_that_does_not_catch_it(tmp_path: Path):
    _compare(tmp_path, """
import sys


def main() -> None:
    k = int(sys.argv[1])
    for i in range(5):
        try:
            try:
                print("i", i)
                if i == k:
                    sys.exit(i + 20)
            except Exception as e:
                print("caught", e)
        finally:
            print("fin", i)
    print("done")


if __name__ == "__main__":
    main()
""", [[str(i)] for i in range(7)])


@pytest.mark.collector
def test_exit_hook_runs_after_the_unwind(tmp_path: Path):
    """The exit hook (the cycle collector's final pass) runs after every `finally` block and cleanup point, and the output
    reaches stdout before the process ends."""
    _compare(tmp_path, """
import sys


class Node:
    nxt: "Node | None"
    v: int

    def __init__(self, v: int) -> None:
        self.v = v
        self.nxt = None


def build(n: int) -> int:
    a = Node(n)
    b = Node(n + 1)
    a.nxt = b
    b.nxt = a
    try:
        print("built", a.v, b.v)
        sys.exit(a.v)
    finally:
        print("unwinding")
    return 0


def main() -> None:
    try:
        build(int(sys.argv[1]))
    finally:
        print("main fin")


if __name__ == "__main__":
    main()
""", [["3"], ["300"]])


def test_a_program_without_finally_keeps_the_direct_exit(tmp_path: Path):
    src = _write(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        sys.exit(n)
    except ValueError:
        return 1
    return 2


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""")
    c = aot.generate(src)
    assert "tpa_exit_int(" in c and "tpa_raise_exit" not in c and "tpa_exit_pending" not in c
    src2 = _write(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        sys.exit(n)
    finally:
        print("x")
    return 0


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", "p2.py")
    c2 = aot.generate(src2)
    assert "tpa_raise_exit" in c2 and "tpa_exit_pending" in c2 and "tpa_exit_int(" not in c2


def test_a_function_without_finally_generates_the_c_it_did(tmp_path: Path):
    """A function with `try` / `except` and no `finally` has no `tp_fin` label, `pend` local or scope bookkeeping."""
    src = _write(tmp_path, """
import sys


def f(n: int) -> int:
    for i in range(3):
        try:
            if i == n:
                break
            return 10 // (n - i)
        except ZeroDivisionError:
            continue
    return 0


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""")
    c = aot.generate(src)
    assert "tp_fin" not in c and "tp_fcatch" not in c and "tpa_exc_bind" not in c


def test_library_build_accepts_finally_inside_an_export(tmp_path: Path):
    from typedpython.aot import program
    src = tmp_path / "lib.py"
    src.write_text("def f(x: int) -> int:\n    try:\n        return 100 // x\n    except ZeroDivisionError:\n"
                   "        return -1\n    finally:\n        print('f')\n")
    assert program.analyze(src, library=True).findings == []


def test_default_mode_is_unaffected(tmp_path: Path):
    from conftest import decorate_compiled
    from typedpython import frontend
    src = tmp_path / "m.py"
    src.write_text(decorate_compiled(
        "def f(x: int) -> int:\n    try:\n        return 10 // x\n    finally:\n        print('f')\n"))
    m = frontend.lower(src)
    assert "f" in m.skipped and not m.functions


# --- sanitizers and failure injection --------------------------------------------------------------------------------

LEAKY = """
import sys


def deep(n: int, s: str, xs: list[str]) -> str:
    t = s + str(n)
    xs.append(t)
    d = {t: n}
    try:
        if n == 0:
            raise ValueError("deep " + t + str(d))
        return deep(n - 1, t + "!", xs)
    finally:
        xs.append("f" + t)


def ret(n: int, s: str) -> str:
    t = ""
    try:
        t = s + str(n)
        if n % 3 == 0:
            raise KeyError(t)
        return t + "r"
    finally:
        u = t + "!"
        if n % 5 == 0:
            return u


def handled(n: int) -> int:
    total = 0
    for i in range(n):
        xs: list[str] = []
        try:
            try:
                r = deep(i, "x" * i, xs)
                total += len(r)
            finally:
                total += len(xs)
        except ValueError as e:
            total += len(str(e)) + len(repr(e))
        try:
            total += len(ret(i, "q" * i))
        except KeyError as e:
            total += len(str(e))
        finally:
            total += 1
    return total


def main() -> None:
    print(handled(int(sys.argv[1])))
    try:
        if int(sys.argv[1]) > 5:
            sys.exit("late " + sys.argv[1])
    finally:
        print("last")


if __name__ == "__main__":
    main()
"""


def test_leaky_corpus_matches_cpython(tmp_path: Path):
    _compare(tmp_path, LEAKY, [["0"], ["1"], ["4"], ["9"]])


def test_failure_injection_leaves_no_use_after_free_and_no_leak(tmp_path: Path):
    """Every n-th string allocation fails with MemoryError (`-DTPA_FAIL_AT`): through `finally` blocks, pending returns and a
    pending exit, the program ends cleanly (no signal, no sanitizer report)."""
    _need_cc()
    src = _write(tmp_path, LEAKY)
    exe = aot.build(src, tmp_path / "leaky_bin", defines=("TPA_FAIL_AT",))
    ran = 0
    for n in range(0, 500, 3):
        env = _env()
        env["TPA_FAIL_AT"] = str(n)
        got = subprocess.run([str(exe), "7"], capture_output=True, env=env)
        ran += 1
        assert got.returncode in (0, 1), (n, got.returncode, got.stderr[-1500:])
        assert b"AddressSanitizer" not in got.stderr and b"LeakSanitizer" not in got.stderr \
            and b"runtime error" not in got.stderr, (n, got.stderr[-1500:])
        if got.returncode == 1:
            assert _last(got.stderr) in (b"MemoryError", b"late 7"), (n, got.stderr[-500:])
    assert ran > 100


# --- the generated matrix --------------------------------------------------------------------------------------------

MATRIX_CASES = int(os.environ.get("TP_S3C_CASES", "520"))
PER_PROGRAM = 26
EXC = ["ValueError", "KeyError", "IndexError", "ZeroDivisionError", "OverflowError", "RuntimeError"]
CATCH = ["ValueError", "LookupError", "ArithmeticError", "Exception", "(KeyError, IndexError)", "ZeroDivisionError",
         "RuntimeError"]


class _Gen:
    """A deterministic random statement tree over one int `x`, the parameter `v`, loops, `try` / `except` / `else` /
    `finally`, `return`, `break`, `continue`, a raise, a runtime error and `sys.exit`, each with a printed tag so the
    order of every block shows in the output."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.tag = 0
        self.names = 0
        self.pure = False       # Pyrefly types `x` as Never in a `finally` that no normal path reaches: no arithmetic on it there

    def next_tag(self) -> int:
        self.tag += 1
        return self.tag

    def cond(self) -> str:
        r = self.rng
        return f"(x + v) % {r.choice([2, 3, 4, 5])} == {r.choice([0, 1])}"

    def simple(self, ind: str, in_loop: bool, depth: int) -> tuple[list[str], int]:
        """One non-compound statement and how it ends control: 0 not at all, 1 `break` / `continue`, 2 `return`, `raise`,
        `sys.exit`. Nothing is emitted after a statement that ended control (CPython allows dead code, the AOT mode does
        not infer types in it)."""
        r = self.rng
        k = r.random()
        t = self.next_tag()
        if k < 0.32:
            return [f'{ind}print("t{t}", x)'], 0
        if k < 0.50 and not self.pure:
            return [f"{ind}x = (x * 3 + {r.randint(1, 9)}) % 1000", f'{ind}print("a{t}", x)'], 0
        if k < 0.62:
            return [f'{ind}print("r{t}")', f'{ind}raise {r.choice(EXC)}("m{t}")'], 2
        if k < 0.70 and not self.pure:
            return [f'{ind}print("z{t}")', f"{ind}x = 7 // (v % 2) + x % 5"], 0
        if k < 0.80:
            return [f'{ind}print("ret{t}")', f"{ind}return x + {r.randint(0, 9)}"], 2
        if k < 0.86 and in_loop:
            return [f'{ind}print("brk{t}")', f"{ind}break"], 1
        if k < 0.92 and in_loop:
            return [f'{ind}print("cnt{t}")', f"{ind}continue"], 1
        if k < 0.95 and depth > 0:
            return [f'{ind}print("exit{t}")', f"{ind}sys.exit({r.choice([0, 1, 2, 3, 7, 255])})"], 2
        if k < 0.97 and not self.pure:
            return [f"{ind}x = helper(v, x)"], 0
        return [f'{ind}print("q{t}", x)'], 0

    def block(self, ind: str, in_loop: bool, depth: int, max_stmts: int = 3) -> tuple[list[str], int]:
        r = self.rng
        out: list[str] = []
        state = 0
        for _ in range(r.randint(1, max_stmts)):
            k = r.random()
            if depth > 0 and k < 0.38:
                lines, state = self.compound(ind, in_loop, depth - 1)
            else:
                lines, state = self.simple(ind, in_loop, depth)
            out += lines
            if state:
                break
        return out, state

    def compound(self, ind: str, in_loop: bool, depth: int) -> tuple[list[str], int]:
        r = self.rng
        k = r.random()
        if k < 0.20:
            body, s1 = self.block(ind + "    ", in_loop, depth)
            out = [f"{ind}if {self.cond()}:"] + body
            s2 = 0
            if r.random() < 0.5:
                eb, s2 = self.block(ind + "    ", in_loop, depth)
                out += [f"{ind}else:"] + eb
            return out, (max(s1, s2) if s1 and s2 else 0)
        if k < 0.34:
            i = f"i{self.next_tag()}"
            body, s1 = self.block(ind + "    ", True, depth)
            return [f"{ind}for {i} in range({r.randint(1, 3)}):"] + body, (2 if s1 == 2 else 0)
        return self.try_stmt(ind, in_loop, depth)

    def try_stmt(self, ind: str, in_loop: bool, depth: int) -> tuple[list[str], int]:
        r = self.rng
        body, sb = self.block(ind + "    ", in_loop, depth)
        out = [f"{ind}try:"] + body
        n_handlers = r.choice([0, 0, 1, 1, 2])
        handler_normal = False
        worst = sb
        for _ in range(n_handlers):
            cls = r.choice(CATCH)
            if r.random() < 0.5:
                self.names += 1
                e = f"e{self.names}"
                out += [f"{ind}except {cls} as {e}:", f'{ind}    print("h", type({e}).__name__, {e})']
            else:
                out += [f"{ind}except {cls}:"]
            hb, sh = self.block(ind + "    ", in_loop, depth)
            out += hb
            handler_normal = handler_normal or sh == 0
            worst = max(worst, sh)
        body_normal = sb == 0
        if n_handlers and r.random() < 0.3:
            eb, se = self.block(ind + "    ", in_loop, depth)
            out += [f"{ind}else:"] + eb
            body_normal = body_normal and se == 0
            worst = max(worst, se)
        normal = body_normal or handler_normal
        sf = 0
        if n_handlers == 0 or r.random() < 0.8:
            saved, self.pure = self.pure, self.pure or not normal
            fb, sf = self.block(ind + "    ", in_loop, depth, 2)
            self.pure = saved
            out += [f"{ind}finally:", f'{ind}    print("fin{self.next_tag()}", x)'] + fb
        else:
            pass
        if sf:
            return out, sf
        return out, (0 if normal else max(worst, 1))


def _matrix_program(seed: int, first: int, count: int) -> tuple[str, int]:
    rng = random.Random(seed)
    lines = ["import sys", "", "",
             "def helper(v: int, x: int) -> int:",
             "    try:",
             "        if (x + v) % 11 == 0:",
             "            raise ValueError(\"helper\")",
             "        if (x + v) % 13 == 0:",
             "            sys.exit(4)",
             "        return x + 1",
             "    finally:",
             "        print(\"helper fin\")",
             "", ""]
    for k in range(count):
        g = _Gen(rng)
        lines += [f"def case{k}(v: int) -> int:", "    x = v"]
        body, state = g.block("    ", False, 3, 4)
        lines += body + ["    return x" if state == 0 else "    return 0"] + ["", ""]
    lines += ["def run(k: int, v: int) -> int:"]
    for k in range(count):
        lines += [f"    if k == {k}:", f"        return case{k}(v)"]
    lines += ["    return -1", "", "",
              "def main() -> None:",
              "    k = int(sys.argv[1])",
              "    if sys.argv[2] == \"all\":",
              "        for v in range(5):",
              "            try:",
              "                print(\"result\", v, run(k, v))",
              "            except Exception as e:",
              "                print(\"exc\", v, type(e).__name__, e)",
              "    else:",
              "        print(\"result\", run(k, int(sys.argv[2])))",
              "", "",
              "if __name__ == \"__main__\":",
              "    main()", ""]
    return "\n".join(lines), count


def _matrix_cases() -> list[tuple[int, int, int]]:
    """(program number, first case, case count) covering MATRIX_CASES cases."""
    out = []
    done = 0
    p = 0
    while done < MATRIX_CASES:
        c = min(PER_PROGRAM, MATRIX_CASES - done)
        out.append((p, done, c))
        done += c
        p += 1
    return out


def test_matrix_of_nested_try_finally_programs_matches_cpython(tmp_path: Path):
    """At least 500 generated nested `try` / `finally` shapes (deterministic seed), several per compiled program, each run
    for five values of `v` in one process (the errors are caught outside) and once more with an uncaught outcome: the exit
    status, standard output and the last stderr line equal CPython's."""
    _need_cc()
    ran = 0
    for p, first, count in _matrix_cases():
        source, n = _matrix_program(20261205 + p, first, count)
        d = tmp_path / f"m{p}"
        d.mkdir()
        src = d / "prog.py"
        src.write_text(source, encoding="utf-8")
        try:
            exe = aot.build(src, d / "prog_bin")
        except aot.AotError as e:
            pytest.fail(f"program {p} refused: {[(f.line, f.rule, f.message) for f in e.findings][:5]}\n{source}")
        for k in range(n):
            for args in ([str(k), "all"], [str(k), str((k + p) % 5)]):
                _same(args, _py(src, args), subprocess.run([str(exe), *args], capture_output=True, env=_env()),
                      f"program {p} case {k}\n{source}")
                ran += 1
    assert ran >= 1000 and MATRIX_CASES >= 500 or os.environ.get("TP_S3C_CASES")
