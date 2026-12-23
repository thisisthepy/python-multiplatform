"""End to end: source -> frontend -> verify -> cgen -> cbuild -> import (SPEC N-8, #41)."""
import dataclasses
import math
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from typedpython import cost, frontend, gate, ir, pipeline, verify

SRC = Path(__file__).parents[2] / "main" / "python"


def interpreted(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem + "_interp", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCALAR = """\


@compiled
def total(n: int) -> float:
    acc: float = 0.0
    for k in range(n):
        acc += k * 0.5
    return acc


@compiled
def fact(n: int) -> int:
    r: int = 1
    for k in range(2, n + 1):
        r = r * k
    return r
"""


def test_scalar_module_compiles_and_matches_cpython(write, tmp_path):
    path = write("scalar.py", SCALAR)
    result = pipeline.compile_module(path, tmp_path / "out")
    assert result.extension is not None, result.skipped
    assert {f.name for f in result.module.functions} >= {"total", "fact"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    assert compiled.total(1000) == ref.total(1000)
    assert compiled.fact(30) == ref.fact(30)              # promotes past i64
    assert compiled.__typedpython_deopts__ >= 1


MIN_MAX = """\


@compiled
def clamp(x: int, lo: int, hi: int) -> int:
    return max(lo, min(x, hi))


@compiled
def fclamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(x, hi))
"""


def test_two_argument_min_and_max_compile(write, tmp_path):
    """#661: the first argument, replaced only by a strictly smaller (larger) second, as CPython's min_max."""
    path = write("mm.py", MIN_MAX)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    assert {f.name for f in result.module.functions} >= {"clamp", "fclamp"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for args in ((5, 0, 3), (-2, 0, 3), (2, 0, 3), (2**70, 0, 2**80), (-2**70, -2**65, 0)):
        assert compiled.clamp(*args) == ref.clamp(*args)
    nan = float("nan")
    for args in ((nan, 0.0, 1.0), (0.5, nan, 1.0), (-0.0, 0.0, 1.0), (0.0, -0.0, 1.0), (2.0, 0.0, 1.0)):
        assert repr(compiled.fclamp(*args)) == repr(ref.fclamp(*args)), args


LOOP = """\


@compiled
def total(xs: list[int]) -> int:
    s = 0
    for x in xs:
        s += x
    return s


@compiled
def positive_sum(xs: list[float]) -> float:
    s = 0.0
    for x in xs:
        if x < 0.0:
            continue
        s += x
    return s
"""


def test_a_for_loop_over_a_list_parameter_compiles(write, tmp_path):
    """`for x in xs` over a `list[int]` / `list[float]` parameter, as CPython's list iterator runs it."""
    path = write("loop.py", LOOP)
    result = pipeline.compile_module(path, tmp_path / "out")
    assert {f.name for f in result.module.functions} >= {"total", "positive_sum"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for xs in ([], [3, -1, 7], [2**62, 2**62, 5]):       # the last passes i64
        assert compiled.total(xs) == ref.total(xs)
    assert compiled.positive_sum([1.5, -2.0, 0.25]) == ref.positive_sum([1.5, -2.0, 0.25]) == 1.75


def test_a_for_loop_over_a_local_list_compiles(write, tmp_path):
    """A local list is iterated the same way (it was refused as an escape before)."""
    path = write("local.py", "@compiled\ndef f(n: int) -> int:\n    x: list[int] = list(range(n))\n"
                             "    s = 0\n    for v in x:\n        s += v * v\n    return s\n")
    result = pipeline.compile_module(path, tmp_path / "out")
    assert "f" in {f.name for f in result.module.functions}, result.skipped
    assert pipeline.load(result).f(10) == interpreted(path).f(10) == 285


SWAP = """\


@compiled
def fib(n: int) -> int:
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    return a


@compiled
def swapped(x: float, y: float) -> float:
    p, q = x, y
    p, q = q, p
    return p * 10.0 + q
"""


def test_a_name_tuple_is_bound_from_a_display_values_first(write, tmp_path):
    """`a, b = b, a + b`: every value first, then the names, as CPython runs it (#655)."""
    path = write("swap.py", SWAP)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    assert {f.name for f in result.module.functions} >= {"fib", "swapped"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for n in (0, 1, 2, 30, 92, 200):                     # 93 and up pass i64
        assert compiled.fib(n) == ref.fib(n)
    assert compiled.swapped(1.5, 2.0) == ref.swapped(1.5, 2.0) == 21.5


@pytest.mark.parametrize("body, why", [
    ("    t = (1, 2)\n    a, b = t\n    return a\n", "tuple display is not supported"),
    ("    a, a = 1, 2\n    return a\n", "binds a name twice"),
])
def test_other_tuple_unpackings_stay_interpreted(write, tmp_path, body, why):
    path = write("other.py", "@compiled\ndef f() -> int:\n" + body)
    result = pipeline.compile_module(path, tmp_path / "out")
    assert "f" in result.skipped and why in result.skipped["f"], result.skipped


FLOAT_SUM = """\


@compiled
def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


@compiled
def total(xs: list[float]) -> float:
    return sum(xs)
"""


def _outcome(f, *args):
    try:
        return repr(f(*args))
    except Exception as e:                                  # noqa: BLE001 (CPython's own exception is the result)
        return f"{type(e).__name__}: {e}"


def test_a_float_sum_with_the_default_start_compiles_and_an_empty_one_deopts(write, tmp_path):
    """#671: the compensated float sum from 0.0; an empty list is CPython's int 0 (a deopt, the interpreter redoes it)."""
    path = write("fsum.py", FLOAT_SUM)
    result = pipeline.compile_module(path, tmp_path / "out")
    assert {f.name for f in result.module.functions} >= {"mean", "total"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for xs in ([], [1.5, 2.25], [-0.0], [1e308, 1e308], [0.1] * 10, [float("nan")], [1e16, 1.0, -1e16]):
        for name in ("mean", "total"):
            assert _outcome(getattr(compiled, name), list(xs)) == _outcome(getattr(ref, name), list(xs)), (name, xs)
    assert compiled.total([]) == 0 and type(compiled.total([])) is int


def test_extension_mode_reasons_do_not_name_the_aot_mode(write, tmp_path):
    path = write("aotmsg.py", "@compiled\ndef a(xs: list[float]) -> float:\n    return max(xs, key=lambda v: (v, v))\n"
                              "\n\n@compiled\ndef b(xs: list[list[int]]) -> list[list[int]]:\n    return sorted(xs)\n"
                              "\n\n@compiled\ndef d(xs: list[int]) -> int:\n    return min(xs, default=xs[0])\n")
    result = pipeline.compile_module(path, tmp_path / "out")
    assert set(result.skipped) == {"a", "b", "d"}, result.skipped
    assert all("AOT" not in why for why in result.skipped.values()), result.skipped


AGGREGATES = """\


@compiled
def isum(xs: list[int]) -> int:
    return sum(xs)


@compiled
def fsum(xs: list[float]) -> float:
    return sum(xs, 0.0)


@compiled
def squares(n: int) -> int:
    return sum(i * i for i in range(n))


@compiled
def any_negative(xs: list[float]) -> bool:
    return any(x < 0.0 for x in xs)
"""


def test_sum_and_any_compile_in_the_extension_mode(write, tmp_path):
    """#659: sum() and any() are the loops comprehensions.py writes; a float sum is CPython's compensated sum."""
    path = write("agg.py", AGGREGATES)
    result = pipeline.compile_module(path, tmp_path / "out")
    assert {f.name for f in result.module.functions} >= {"isum", "fsum", "squares", "any_negative"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    inf, nan = float("inf"), float("nan")
    for xs in ([], [2**62, 2**62, 1], [3, -4]):
        assert compiled.isum(xs) == ref.isum(xs)
    for fs in ([], [0.1] * 10 + [1e100, 1.0, -1e100], [inf, 1.0], [1e308, 1e308], [-0.0], [1e16, 1.0, -1e16]):
        assert repr(compiled.fsum(fs)) == repr(ref.fsum(fs)), fs
    assert repr(compiled.fsum([inf, -inf])) == repr(ref.fsum([inf, -inf])) == "nan"
    assert compiled.fsum([0.1] * 10 + [1e100, 1.0, -1e100]) == 2.0      # a naive loop gives 0.0
    assert compiled.squares(100) == ref.squares(100)
    for fs in ([], [1.0, -0.0], [nan], [2.0, -1.0]):
        assert compiled.any_negative(fs) == ref.any_negative(fs)


MIN_MAX_LIST = """\


@compiled
def largest(xs: list[int]) -> int:
    return max(xs)


@compiled
def smallest(xs: list[float]) -> float:
    m = min(xs)
    return m


@compiled
def largest_or(xs: list[int]) -> int:
    return max(xs, default=-1)
"""


def test_min_and_max_of_a_list_compile_and_raise_as_cpython(write, tmp_path):
    """#663: min(xs) / max(xs) keep the first of equal items, and of an empty list raise CPython's ValueError."""
    path = write("mml.py", MIN_MAX_LIST)
    result = pipeline.compile_module(path, tmp_path / "out")
    assert {f.name for f in result.module.functions} >= {"largest", "smallest", "largest_or"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for xs in ([3, 9, 2, 9], [2**70, 1], [-5]):
        assert compiled.largest(xs) == ref.largest(xs)
    nan = float("nan")
    for fs in ([1.0, -0.0, 0.0], [0.0, -0.0], [nan, 1.0], [1.0, nan, 0.5]):
        assert repr(compiled.smallest(fs)) == repr(ref.smallest(fs)), fs
    assert compiled.largest_or([]) == ref.largest_or([]) == -1
    for f, name in ((compiled.largest, "max"), (compiled.smallest, "min")):
        with pytest.raises(ValueError, match=rf"^{name}\(\) iterable argument is empty$"):
            f([])


LIST_COMPS = """\


@compiled
def squares(n: int) -> list[int]:
    return [i * i for i in range(n)]


@compiled
def evens(xs: list[int]) -> list[int]:
    out = [x for x in xs if x % 2 == 0]
    return out


@compiled
def scaled(xs: list[float], k: float) -> list[float]:
    return [x * k for x in xs]


@compiled
def pairs_sum(n: int) -> list[int]:
    return [i + j for i in range(n) for j in range(i)]
"""


def test_list_comprehensions_build_real_lists(write, tmp_path):
    """#667: a comprehension's list is a list object, appended to by PyList_Append; each call makes a new one."""
    path = write("lc.py", LIST_COMPS)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    assert {f.name for f in result.module.functions} >= {"squares", "evens", "scaled", "pairs_sum"}, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for n in (0, 1, 6):
        assert compiled.squares(n) == ref.squares(n)
        assert compiled.pairs_sum(n) == ref.pairs_sum(n)
    for xs in ([], [1, 2, 2**70, 4, 7]):
        assert compiled.evens(xs) == ref.evens(xs)
    assert repr(compiled.scaled([1.5, -0.0, 2.0], 2.0)) == repr(ref.scaled([1.5, -0.0, 2.0], 2.0))
    a, b = compiled.squares(3), compiled.squares(3)
    assert type(a) is list and a == b and a is not b


def test_other_methods_of_a_list_object_keep_cpython_behaviour(write, tmp_path):
    path = write("other.py", "@compiled\ndef f(n: int) -> int:\n    xs: list[int] = []\n"
                             "    xs.append(n)\n    xs.insert(0, n)\n    return len(xs)\n")
    result = pipeline.compile_module(path, tmp_path / "out")
    assert pipeline.load(result).f(4) == 2


def test_unsupported_functions_stay_interpreted_with_a_reason(write, tmp_path):
    path = write("mixed.py", SCALAR + """

@compiled
def greet(name: str) -> str:
    return name[1:]
""")
    result = pipeline.compile_module(path, tmp_path / "out")
    assert "greet" in result.skipped and result.skipped["greet"]
    assert pipeline.load(result).greet("xy") == "y"


def test_a_module_with_nothing_to_compile_produces_no_extension(write, tmp_path):
    path = write("plain.py", "def f(x: int) -> int:\n    return x\n")
    result = pipeline.compile_module(path, tmp_path / "out")
    assert result.extension is None


def test_gate_errors_block_compilation(write, tmp_path):
    path = write("bad.py", "@compiled\ndef f(x):\n    return x\n")
    with pytest.raises(pipeline.CompileError, match="implicit-any-parameter"):
        pipeline.compile_module(path, tmp_path / "out")


DEMO = """\
import sys


@compiled
def total(n: int) -> float:
    acc: float = 0.0
    for k in range(n):
        acc += k * 0.5
    return acc


@compiled
def main() -> None:
    print(f"{total(int(sys.argv[1])):.3f}")
"""


def test_demo_reports_identical_output(write, tmp_path):
    path = write("demo_mod.py", DEMO)
    env = dict(os.environ, PYTHONPATH=str(SRC))
    result = subprocess.run(
        [sys.executable, "-m", "typedpython", "demo", "--out", str(tmp_path / "b"), str(path), "1000"],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "identical output" in result.stdout and "249750.000" in result.stdout
    assert "compiled functions: total" in result.stdout


ARRAY_CALLBACK = """\
from typing import Callable


@compiled
def first_after(xs: list[float], cb: Callable[[], None]) -> float:
    cb()
    return xs[0]


@compiled
def fill_then(xs: list[float], cb: Callable[[], None]) -> None:
    xs[1] = 5.0
    cb()
"""


def test_array_function_with_a_callback_matches_cpython(write, tmp_path):
    # #203: the callback changes the list; a copy-in would read or write back stale values
    path = write("arrcb.py", ARRAY_CALLBACK)
    result = pipeline.compile_module(path, tmp_path / "out")
    assert "first_after" in result.skipped and "fill_then" in result.skipped, result.skipped
    compiled, ref = pipeline.load(result), interpreted(path)
    for mod in (compiled, ref):
        xs = [1.0, 2.0, 3.0]
        def cb():
            xs[0] = 100.0
            xs[1] = 7.0
        assert mod.first_after(xs, cb) == 100.0
        ys = [1.0, 2.0, 3.0]
        def cb2():
            ys[1] = 9.0
        mod.fill_then(ys, cb2)
        assert ys == [1.0, 9.0, 3.0]


GC_REACHABLE = """\


@compiled
class Cell:
    a: object
    b: object
    __slots__ = ("a", "b")

    def __init__(self, a: object, b: object) -> None:
        self.a = a
        self.b = b


@compiled
def seta(c: Cell, v: object) -> None:
    c.a = v


@compiled
def fresh(a: object, n: int) -> object:
    c = Cell(None, None)
    seta(c, a)
    s: object = None
    for i in range(n):
        s = c.a
    return s
"""


def test_a_fresh_local_does_not_exempt_the_callee_class_guard(tmp_path):
    # N-12: on free-threaded CPython another thread can reach even a just-allocated object
    # through gc.get_objects() and assign __class__, so the callee's `type(x) is C` entry guard
    # can fail. The impure caller must be skipped (verify/deopt-impure), never a CGenError.
    path = tmp_path / "gcreach.py"
    path.write_text(GC_REACHABLE)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    assert "fresh" in result.skipped, result.skipped
    assert "deopt" in result.skipped["fresh"], result.skipped["fresh"]
    assert "seta" in [f.name for f in result.module.functions]
    mod = pipeline.load(result)
    c = mod.Cell(None, None)
    mod.seta(c, 7)
    assert c.a == 7


def test_default_fp_flags_stay_exact_and_fastmath_is_per_function_only(write, tmp_path):
    """#153 / #332: by default, `-ffp-contract=off` and `-fno-fast-math` on GCC/Clang and
    `/fp:precise` on MSVC are pinned so floating-point arithmetic is bit-identical to CPython.
    `@compiled(fastmath=True)` opts in for that function only (not CPython-identical), leaving
    sibling `@compiled` functions in the same module exact."""
    from typedpython import cbuild, cgen, frontend, verify

    assert "-ffp-contract=off" in cbuild.DEFAULT_FLAGS
    assert "-fno-fast-math" in cbuild.DEFAULT_FLAGS
    assert "/fp:precise" in cbuild.MSVC_DEFAULT_FLAGS
    assert not any("fast" in f for f in cbuild.MSVC_DEFAULT_FLAGS)

    path = write(
        "fp_mod.py",
        """
        @compiled
        def fma_exact(a: float, b: float, c: float) -> float:
            return a * b + c

        @compiled(fastmath=True)
        def fma_fast(a: float, b: float, c: float) -> float:
            return a * b + c

        @compiled
        def calls_fast_and_adds(a: float, b: float, c: float) -> float:
            # caller is exact: its own `a * b + c` must not contract even though it calls `fma_fast`
            _ = fma_fast(1.0, 2.0, 3.0)
            return a * b + c
        """,
    )
    proved, _ = verify.verify(frontend.lower(path))
    c_text = cgen.generate(proved, path)
    assert "#pragma STDC FP_CONTRACT OFF" in c_text
    assert "\nTP_FASTMATH_BEGIN\n" in c_text and "\nTP_FASTMATH_END\n" in c_text
    # Only `fma_fast` is wrapped in standalone TP_FASTMATH_BEGIN / TP_FASTMATH_END lines:
    assert c_text.count("\nTP_FASTMATH_BEGIN\n") == 1
    assert c_text.count("\nTP_FASTMATH_END\n") == 1

    res = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    mod = pipeline.load(res)
    ref = interpreted(path)
    # 1 + 2**-27 squared: exact double product rounds to 1 + 2**-26, while FMA(a, a, -1.0) keeps 2**-54
    a = 1.0 + 2.0**-27
    c = -1.0
    want_exact = ref.fma_exact(a, a, c)
    assert mod.fma_exact(a, a, c) == want_exact
    assert mod.calls_fast_and_adds(a, a, c) == want_exact
    # fma_fast runs and returns a float (on targets with FMA it equals 2**-26 + 2**-54; either is valid under fastmath)
    got_fast = mod.fma_fast(a, a, c)
    assert isinstance(got_fast, float)



_NAN_SRC = """
@compiled(fastmath=True)
def nan_count(xs: list[float]) -> int:
    n = 0
    for i in range(len(xs)):
        x = xs[i]
        if x != x:
            n += 1
    return n

@compiled(fastmath=True)
def is_nan(x: float) -> bool:
    return x != x
"""


def _real_gcc():
    """A GCC driver that is really GCC (macOS `gcc` is clang), or None."""
    import shutil
    import subprocess
    for name in ("gcc", "gcc-15", "gcc-14", "gcc-13"):
        exe = shutil.which(name)
        if exe:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True).stdout
            if "clang" not in out.lower():
                return exe
    return None


def test_gcc_fastmath_scope_is_reassociation_and_contract_only(write):
    """#368: GCC's fastmath macro allows the same scope as clang and MSVC, reassociation and FMA
    contraction (plus the no-signed-zeros / no-trapping-math that associative-math needs); never
    `fast-math`, whose finite-math-only folds `x != x` to false."""
    from typedpython import cgen, frontend, verify

    path = write("fm_scope.py", _NAN_SRC)
    proved, _ = verify.verify(frontend.lower(path))
    c_text = cgen.generate(proved, path)
    gcc_line = next(l for l in c_text.splitlines() if "define TP_FASTMATH_BEGIN" in l and "GCC" in l)
    assert "fast-math" not in gcc_line
    for opt in ("associative-math", "no-signed-zeros", "no-trapping-math", "fp-contract=fast"):
        assert opt in gcc_line, (opt, gcc_line)
    assert "finite-math" not in gcc_line


def test_fastmath_keeps_nan_checks(write, tmp_path):
    """#368: `x != x` inside a fastmath function still detects NaN (host compiler)."""
    path = write("fm_nan.py", _NAN_SRC)
    res = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    assert {f.name for f in res.module.functions} == {"nan_count", "is_nan"}, res.skipped
    mod = pipeline.load(res)
    nan = float("nan")
    assert mod.is_nan(nan) is True and mod.is_nan(1.0) is False
    assert mod.nan_count([1.0, nan, 2.0, nan]) == 2


def test_fastmath_keeps_nan_checks_under_gcc(write, tmp_path, monkeypatch):
    """#368: the same under a real GCC (Linux CI); skipped where no GCC is installed."""
    import sys
    from typedpython import cbuild
    gcc = _real_gcc()
    if gcc is None or sys.platform == "win32":
        pytest.skip("no real GCC on this host")
    monkeypatch.setattr(cbuild, "compiler", lambda: [gcc])
    path = write("fm_nan_gcc.py", _NAN_SRC)
    # GCC only warns on an optimize option it does not know; make that an error so a dropped
    # option cannot pass silently.
    from typedpython import cgen, frontend, verify
    proved, _ = verify.verify(frontend.lower(path))
    c_file = tmp_path / "fm_nan_gcc.c"
    c_file.write_text(cgen.generate(proved, path))
    chk = subprocess.run([gcc, "-fsyntax-only", "-Werror=pragmas", "-Werror=attributes",
                          f"-I{cbuild._python_include(None)}", f"-I{cbuild.RUNTIME_DIR}", str(c_file)],
                         capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr
    res = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    assert {f.name for f in res.module.functions} == {"nan_count", "is_nan"}, res.skipped
    mod = pipeline.load(res)
    nan = float("nan")
    assert mod.is_nan(nan) is True
    assert mod.nan_count([1.0, nan, 2.0, nan]) == 2


def test_msvc_fastmath_scope_is_contract_only(write):
    """#368: cl.exe has no reassociation-only switch; `float_control(precise, off)` is /fp:fast and
    folds `x != x` (seen on Windows CI). MSVC's fastmath macro enables FMA contraction only."""
    from typedpython import cgen, frontend, verify

    path = write("fm_msvc.py", _NAN_SRC)
    proved, _ = verify.verify(frontend.lower(path))
    lines = cgen.generate(proved, path).splitlines()
    i = lines.index("#elif defined(_MSC_VER)", next(k for k, l in enumerate(lines) if "TP_FASTMATH_BEGIN" in l))
    begin = next(l for l in lines[i:] if "define TP_FASTMATH_BEGIN" in l)
    assert "fp_contract(on)" in begin, begin
    assert "float_control" not in begin and "precise" not in begin, begin


IMPORT_MATH = """\


@compiled
def dist(x: float, y: float) -> float:
    import math
    return math.sqrt(x * x + y * y)


@compiled
def root_of_product(a: int, b: int) -> float:
    import math
    c = a * b
    return math.sqrt(c)


@compiled
def twice(x: float) -> float:
    return dist(x, x) + dist(x, 0.0)


@compiled
def aliased(x: float) -> float:
    import math as m
    return m.sqrt(x)


@compiled
def from_import(x: float) -> float:
    from math import sqrt
    return sqrt(x)


@compiled
def as_object(x: float) -> float:
    import math
    f = math.sqrt
    return f(x)
"""


class _FakeMath:
    @staticmethod
    def sqrt(v):
        return ("fake", v)


def test_an_import_math_first_in_a_function_compiles_and_imports_once(write, tmp_path, monkeypatch):
    """#673: `import math` as the first statement of a pure function: the wrapper imports once, the body
    uses the module natively; any other result of the import, and any redo after it, runs the rest of
    the body interpreted, so `__import__` is called exactly as often as CPython calls it."""
    import builtins
    path = write("imath.py", IMPORT_MATH)
    result = pipeline.compile_module(path, tmp_path / "out")
    names = {f.name for f in result.module.functions}
    assert {"dist", "root_of_product"} <= names, result.skipped
    assert {"aliased", "from_import", "as_object"}.isdisjoint(names)
    assert "used as an object" in result.skipped["as_object"]
    compiled = pipeline.load(result)
    ref = interpreted(path)
    calls = (("dist", 3.0, 4.0), ("dist", -0.0, 0.0), ("dist", float("nan"), 1.0),
             ("root_of_product", 3, 12), ("root_of_product", 2 ** 40, 2 ** 40),   # the product deopts (> i64)
             ("root_of_product", -1, 4), ("twice", 1.5))

    # exactly as many imports as CPython makes: one per call of a function holding the import; also when a monitoring tool
    # was on before the call, so the wrapper looks again whether one is (it imported `sys` through the program's `__import__`)
    real = builtins.__import__
    for name, *args in calls:
        sys.monitoring.use_tool_id(3, "typedpython-test")
        try:
            sys.monitoring.set_events(3, sys.monitoring.events.PY_START)
            sys.monitoring.set_events(3, 0)
        finally:
            sys.monitoring.free_tool_id(3)
        counts, outs = [], []
        for m in (compiled, ref):
            seen = []

            def counting(*a, **k):
                seen.append(a[0])
                return real(*a, **k)
            monkeypatch.setattr(builtins, "__import__", counting)
            try:
                outs.append(_outcome(getattr(m, name), *args))
            finally:
                monkeypatch.setattr(builtins, "__import__", real)
            counts.append(seen)
        assert outs[0] == outs[1], (name, args, outs)
        assert counts[0] == counts[1], (name, args, counts)
    # an import that is not the math module: the rest of the body runs with it, the import made once
    for how in ("import", "modules"):
        counts = []
        outs = []
        for m in (compiled, ref):
            seen = []
            if how == "import":
                def fake(*a, **k):
                    seen.append(a[0])
                    return _FakeMath if a[0] == "math" else real(*a, **k)
                monkeypatch.setattr(builtins, "__import__", fake)
            else:
                monkeypatch.setitem(sys.modules, "math", _FakeMath)
            try:
                outs.append((_outcome(m.dist, 3.0, 4.0), _outcome(m.root_of_product, 2 ** 40, 2 ** 40)))
            finally:
                monkeypatch.undo()
            counts.append(len(seen))
        assert outs[0] == outs[1] and outs[0][0] == repr(("fake", 25.0)), (how, outs)
        assert counts[0] == counts[1], (how, counts)
    # an import that raises: CPython's exception
    def failing(*a, **k):
        raise ImportError("no math today")
    outs = []
    for m in (compiled, ref):
        monkeypatch.setattr(builtins, "__import__", failing)
        try:
            outs.append(_outcome(m.dist, 3.0, 4.0))
        finally:
            monkeypatch.undo()
    assert outs[0] == outs[1] and "no math today" in outs[0]


IFEXP = """\


@compiled
def sign(x: int) -> int:
    return 1 if x > 0 else -1 if x < 0 else 0


@compiled
def safe_div(a: int, b: int) -> int:
    return a // b if b != 0 else 0


@compiled
def collatz(n: int) -> int:
    steps = 0
    while n != 1:
        n = n // 2 if n % 2 == 0 else 3 * n + 1
        steps += 1
    return steps


@compiled
def fclip(x: float, hi: float) -> float:
    return hi if x > hi else x


@compiled
def both(a: bool, b: bool) -> bool:
    return (a if b else not a) and b


@compiled
def mixed(x: float) -> float:
    return x if x > 0 else 0
"""


def test_a_conditional_expression_compiles_and_evaluates_only_its_branch(write, tmp_path):
    """#677: `a if c else b` of two ints, floats or bools: compiled, only the chosen branch evaluated
    (`safe_div(1, 0)` does not divide), a deopt inside a branch (`3 * n + 1` past i64) redoes the call;
    branches of two types stay interpreted with a reason."""
    path = write("ifexp.py", IFEXP)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    names = {f.name for f in result.module.functions}
    assert {"sign", "safe_div", "collatz", "fclip", "both"} <= names, result.skipped
    assert "mixed" not in names and "both are ints, both floats or both bools" in result.skipped["mixed"]
    compiled = pipeline.load(result)
    ref = interpreted(path)
    calls = [("sign", 5), ("sign", -3), ("sign", 0), ("safe_div", 7, 2), ("safe_div", 1, 0),
             ("safe_div", -7, 2), ("collatz", 27), ("collatz", 1), ("collatz", 2 ** 62 + 1),
             ("fclip", 3.5, 2.0), ("fclip", float("nan"), 2.0), ("fclip", -0.0, 0.0),
             ("both", True, True), ("both", False, True), ("both", True, False)]
    for name, *args in calls:
        assert _outcome(getattr(compiled, name), *args) == _outcome(getattr(ref, name), *args), (name, args)


ZIP_ENUM_IN = """\


@compiled
def dot(xs: list[float], ys: list[float]) -> float:
    s = 0.0
    for a, b in zip(xs, ys):
        s += a * b
    return s


@compiled
def argmax(xs: list[float]) -> int:
    best = 0
    for i, x in enumerate(xs):
        if x > xs[best]:
            best = i
    return best


@compiled
def weighted(xs: list[int]) -> int:
    t = 0
    for i, x in enumerate(xs, 1):
        if x < 0:
            continue
        t += i * x
    return t


@compiled
def triple(xs: list[int], ys: list[int], zs: list[int]) -> int:
    t = 0
    for a, b, c in zip(xs, ys, zs):
        t += a * b - c
    return t


@compiled
def contains(xs: list[int], v: int) -> bool:
    return v in xs


@compiled
def missing(xs: list[float], v: float) -> bool:
    return v not in xs


@compiled
def guarded(xs: list[int], v: int) -> bool:
    return v > 0 and v in xs
"""


def test_zip_enumerate_and_in_of_list_parameters_compile_with_cpython_results(write, tmp_path):
    """#682: zip() and enumerate() loops and `in` of list parameters compile. zip stops at the shortest list, an
    element of another type deopts, and a NaN searched for deopts: CPython's `in` tests identity first, so the very
    NaN object in the list is found (`nan in [nan]`) while an equal-but-other NaN is not."""
    path = write("zipenum.py", ZIP_ENUM_IN)
    result = pipeline.compile_module(path, tmp_path / "out")
    names = {f.name for f in result.module.functions}
    assert {"dot", "argmax", "weighted", "triple", "contains", "missing", "guarded"} <= names, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    nan = float("nan")
    calls = [("dot", [1.0, 2.0, 3.0], [4.0, 5.0]), ("dot", [], [1.0]), ("dot", [1.0, 2], [3.0, 4.0]),
             ("argmax", [1.0, 5.0, 3.0]), ("argmax", []), ("argmax", [nan, 1.0]),
             ("weighted", [3, -1, 4]), ("weighted", []), ("weighted", [2 ** 62, 2 ** 62]),
             ("triple", [1, 2, 3], [4, 5, 6], [7, 8]), ("triple", [], [1], [2]),
             ("contains", [1, 2, 3], 2), ("contains", [1, 2, 3], 4), ("contains", [], 0), ("contains", [1, "a"], 1),
             ("missing", [1.0, 2.0], 2.0), ("missing", [1.0], 3.0), ("missing", [nan], nan),
             ("missing", [0.0], -0.0), ("guarded", [1, 2], 2), ("guarded", [-1], -1)]
    for name, *args in calls:
        assert _outcome(getattr(compiled, name), *args) == _outcome(getattr(ref, name), *args), (name, args)
    x = float("nan")
    xs = [x]
    assert compiled.missing(xs, x) is False and ref.missing(xs, x) is False      # the very NaN object: found
    assert compiled.missing([float("nan")], x) is True                            # another NaN: not found


ROUND_N = """\


@compiled
def avg_round(xs: list[float]) -> float:
    return round(sum(xs) / len(xs), 2)


@compiled
def r(x: float) -> float:
    return round(x, 1) + round(x, 0)
"""


def test_round_of_a_float_to_digits_compiles_and_an_empty_sum_still_deopts(write, tmp_path):
    """#684: round(x, n) of a float is CPython's float.__round__ (the function stays pure), so an empty float sum,
    CPython's int 0, still redoes the call: `avg_round([])` raises ZeroDivisionError as CPython does."""
    path = write("roundn.py", ROUND_N)
    result = pipeline.compile_module(path, tmp_path / "out")
    fns = {f.name: f for f in result.module.functions}
    assert {"avg_round", "r"} <= set(fns), result.skipped
    assert fns["avg_round"].pure
    compiled = pipeline.load(result)
    ref = interpreted(path)
    nan, inf = float("nan"), float("inf")
    calls = [("avg_round", [1.0, 2.0, 2.0]), ("avg_round", [2.675]), ("avg_round", []), ("avg_round", [1, 2.5]),
             ("avg_round", [1e308, 1e308]), ("avg_round", [nan]), ("r", 0.25), ("r", -0.5), ("r", 2.5),
             ("r", nan), ("r", -inf), ("r", 1e300), ("r", -0.04)]
    for name, *args in calls:
        assert _outcome(getattr(compiled, name), *args) == _outcome(getattr(ref, name), *args), (name, args)


POW_ABS = """\


@compiled
def power_sum(n: int) -> int:
    return sum(k ** 2 for k in range(n))


@compiled
def ipow(a: int, b: int) -> int:
    r: int = a ** b
    return r


@compiled
def inv(a: int) -> float:
    return a ** -1


@compiled
def fpow(x: float, y: float) -> float:
    r: float = x ** y
    return r


@compiled
def hypot_abs(x: float, y: float) -> float:
    return abs(x) + abs(y)


@compiled
def logged(a: int, b: int, out: list[int]) -> int:
    out[0] = a
    r: int = a ** b
    return r
"""


def test_power_and_abs_of_a_float_compile_with_cpython_results(write, tmp_path):
    """#679: `**` of ints and floats and abs() of a float compile; where CPython leaves i64 or float
    (a negative exponent, a result past i64, a complex, a raise) the call is redone in the interpreter.
    A function with effects cannot redo the call: its `**` is CPython's own object (`logged` then stays
    interpreted, its object result cannot be returned as an int). (The gate types `a ** b` of
    two names as Any, so the tests bind it to an annotated name.)"""
    path = write("powabs.py", POW_ABS)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    names = {f.name for f in result.module.functions}
    assert {"power_sum", "ipow", "inv", "fpow", "hypot_abs"} <= names, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    calls = [("power_sum", 10), ("power_sum", 0), ("ipow", 3, 4), ("ipow", -2, 63), ("ipow", 2, 63),
             ("ipow", 10, 30), ("ipow", 2, -1), ("ipow", 0, 0), ("ipow", 0, -1), ("ipow", -1, 2 ** 62),
             ("inv", 4), ("inv", 0), ("fpow", 2.0, 0.5), ("fpow", -8.0, 1 / 3), ("fpow", 0.0, -1.0),
             ("fpow", 10.0, 400.0), ("fpow", -2.0, 3.0), ("fpow", float("nan"), 0.0),
             ("fpow", float("-inf"), 3.0), ("fpow", -0.0, 3.0), ("hypot_abs", -3.5, 2.0),
             ("hypot_abs", -0.0, float("-inf")), ("hypot_abs", float("nan"), 1.0)]
    for name, *args in calls:
        assert _outcome(getattr(compiled, name), *args) == _outcome(getattr(ref, name), *args), (name, args)
    for a, b in ((2, 100), (2, -2), (3, 4)):
        got, want = [0], [0]
        assert _outcome(compiled.logged, a, b, got) == _outcome(ref.logged, a, b, want)
        assert got == want == [a]


STR_QUERY = """\


@compiled
def str_len(s: str) -> int:
    return len(s)


@compiled
def word_len(s: str) -> int:
    return len(s.split())


@compiled
def is_note(s: str) -> bool:
    return s.startswith("# ") or s.endswith("\u20ac\U0001f600")


@compiled
def any_start(s: str) -> bool:
    return s.startswith("")


@compiled
def mean_word(s: str) -> float:
    n = len(s.split())
    return len(s) / n if n > 0 else 0.0


@compiled
def twice(s: str) -> int:
    return word_len(s) * 2


@compiled
def put_answers(out: list[object], s: str) -> None:
    out.append(is_note(s))
    out.append(any_start(s))
    out.append(word_len(s))


@compiled
def rebound(s: str) -> int:
    s = s + "x"
    return len(s)


@compiled
def split_by(s: str) -> int:
    return len(s.split(","))
"""


class _OddStr(str):
    def __len__(self):
        return 77

    def split(self, *a):
        return [0] * 99

    def startswith(self, *a):
        return "odd"


def test_questions_about_a_str_parameter_compile_and_follow_cpython(write, tmp_path, monkeypatch):
    """#670: len(s), len(s.split()) and s.startswith/endswith("..") of an exact str are native; a subclass, another
    type or a replaced `len` is answered by the interpreter."""
    import builtins
    path = write("strq.py", STR_QUERY)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    names = {f.name for f in result.module.functions}
    asked = ("str_len", "word_len", "is_note", "any_start", "mean_word", "twice")
    assert set(asked) <= names, result.skipped
    assert {"rebound", "split_by"}.isdisjoint(names)
    compiled = pipeline.load(result)
    ref = interpreted(path)

    def same(args):
        for name in asked:
            got, want = (_outcome(getattr(m, name), *args) for m in (compiled, ref))
            assert got == want, (name, args, got, want)

    spaces = [chr(c) for c in range(sys.maxunicode + 1) if chr(c).isspace()]
    assert len(spaces) > 20
    texts = ["", " ", "a", " a  b ", "a b c", "# note", "#", "\ud55c\uad6d\uc5b4 \ubb38\uc7a5", "caf\u00e9 \u00fc", "x\u20ac\U0001f600",
             "\U0001f600 \U0001f601", "\ud800", "\ud800 \udfff a", "a\0b \0", "\u200b \u200b", "e\u0301 x", "".join(spaces),
             "x".join(spaces), "x" + "".join(spaces) + "\U0001f600"]
    texts += [f"{sp}a{sp}{sp}b" for sp in spaces] + [chr(c) for c in range(256)]
    before = compiled.__typedpython_deopts__
    for t in texts:
        same((t,))
    assert compiled.__typedpython_deopts__ == before        # every str, whatever its text, is answered natively
    for odd in (_OddStr("a b"), None, 3, b"a b", ["a", "b"], ("x",)):
        same((odd,))

    for fn in (len, lambda x: "many"):              # a caller with effects keeps an answer of another type (#688)
        for t in ("a b", _OddStr("a b"), None):
            outs = []
            for m in (compiled, ref):
                out: list[object] = []
                with monkeypatch.context() as mp:
                    mp.setattr(builtins, "len", fn)
                    outcome = _outcome(m.put_answers, out, t)
                outs.append((outcome, repr(out)))
            assert outs[0] == outs[1], t

    # a replaced len, in builtins and in the module, and its removal; then the real one again
    seen = []

    def fake(x):
        seen.append(x)
        return 1000
    for fn in (fake, max, "".__len__):
        counts = []
        for m in (compiled, ref):
            seen.clear()
            with monkeypatch.context() as mp:
                mp.setattr(builtins, "len", fn)
                out = [_outcome(getattr(m, n), "a b") for n in ("str_len", "word_len", "twice", "is_note")]
            counts.append((out, list(seen)))
        assert counts[0] == counts[1], fn
        counts = []
        for m in (compiled, ref):
            seen.clear()
            m.len = fn
            out = [_outcome(getattr(m, n), "a b") for n in ("str_len", "word_len", "twice")]
            del m.len
            counts.append((out, list(seen)))
        assert counts[0] == counts[1], fn
    outs = []
    for m in (compiled, ref):
        with monkeypatch.context() as mp:
            mp.delattr(builtins, "len")
            out = _outcome(m.word_len, "a b")
        outs.append(out)
    assert outs[0] == outs[1]
    same(("a b",))

    # a profiler sees the calls CPython makes
    events = []
    for m in (compiled, ref):
        log = []
        sys.setprofile(lambda frame, event, arg: log.append((event, getattr(arg, "__name__", None)))
                       if event.startswith("c_") else None)
        try:
            m.word_len("a b")
            m.is_note("a b")
        finally:
            sys.setprofile(None)
        events.append([e for e in log if e[1] in ("len", "split", "startswith", "endswith")])
    assert events[0] == events[1] and ("c_call", "split") in events[0]


REDO_TYPE = """\


@compiled
def power(a: int, b: int) -> int:
    r: int = a ** b
    return r


@compiled
def fpower(a: float, b: float) -> float:
    r: float = a ** b
    return r


@compiled
def halves(n: int) -> float:
    xs = [0.5] * n
    return sum(xs)


@compiled
def square(a: int) -> int:
    return a ** 2


@compiled
def through(a: int, b: int) -> int:
    return power(a, b) + 1


@compiled
def put(out: list[object], a: int, b: int) -> None:
    out.append(power(a, b))
    out.append(through(a, b))
    out.append(square(a))


@compiled
def put_floats(out: list[object], a: float, b: float, n: int) -> None:
    out.append(fpower(a, b))
    out.append(halves(n))
"""


def test_a_redo_that_changes_the_type_keeps_cpythons_value(write, tmp_path):
    """#688: a function with effects calls a function whose redo may give another type as an object."""
    path = write("redotype.py", REDO_TYPE)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    by_name = {f.name: f for f in result.module.functions}
    assert set(by_name) == {"power", "fpower", "halves", "square", "through", "put", "put_floats"}, result.skipped
    redone = {c.function for f in by_name.values() for c in cost._walk(f.body) if isinstance(c, ir.Call) and c.redo}
    assert redone == {"square"}                         # still a direct call: its redo is an int too
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for name, *args in (("put", 2, 3), ("put", 2, -1), ("put", 0, -1), ("put", 7, 80), ("put", 2 ** 40, 1),
                        ("put_floats", 2.0, 0.5, 3), ("put_floats", -8.0, 0.5, 0), ("put_floats", 0.0, -1.0, 1)):
        outs = []
        for m in (compiled, ref):
            out: list[object] = []
            outs.append((_outcome(getattr(m, name), out, *args), repr(out)))
        assert outs[0] == outs[1], (name, args)
    # the verifier's own check: the same calls marked as redo calls are refused
    lowered = frontend.lower(path)
    put = next(f for f in lowered.functions if f.name == "put")
    call = ir.Call(ir.Type.INT, "power", (ir.Local(ir.Type.I64, "a"), ir.Local(ir.Type.I64, "b")), redo=True)
    bad = dataclasses.replace(put, body=(ir.ExprStmt(ir.Box(ir.Type.OBJ, call)),))
    _, diags = verify.verify(dataclasses.replace(
        lowered, functions=tuple(bad if f.name == "put" else f for f in lowered.functions)))
    assert any(d.rule == "verify/redo" and "another type" in d.message for d in diags), diags


STR_SPLIT = """\


@compiled
def word_count(s: str) -> int:
    words = s.split()
    return len(words)


@compiled
def total(s: str) -> int:
    n = 0
    for w in s.split():
        n += len(w)
    return n


@compiled
def longest(s: str) -> int:
    best = 0
    words: list[str] = s.split()
    for w in words:
        if w.startswith("#"):
            continue
        if len(w) > best:
            best = len(w)
        if best > 20:
            break
    return best


@compiled
def pairs(s: str) -> int:
    n = 0
    for a in s.split():
        for b in s.split():
            if len(a) == len(b):
                n += 1
    return n


@compiled
def last(s: str) -> object:
    w = "none"
    for w in s.split():
        n = len(w)
    return w


@compiled
def the_list(s: str) -> list[str]:
    words = s.split()
    return words


@compiled
def rebinds(s: str) -> int:
    n = 0
    words = s.split()
    for w in words:
        words = w.split()
        n += len(words)
    return n


@compiled
def big(s: str) -> int:
    n = 1
    for w in s.split():
        n = n * 10000000000
    return n


@compiled
def grown(s: str) -> object:
    words = s.split()
    words.append("x")
    n = 0
    for w in words:
        n += len(w)
    return n


@compiled
def counts(s: str) -> dict[str, int]:
    d: dict[str, int] = {}
    for w in s.split():
        d[w] = d.get(w, 0) + 1
    return d
"""


def test_the_words_of_a_str_parameter_loop_natively(write, tmp_path, monkeypatch):
    """#670: `words = s.split()`, len(words) and a `for` over the words in a pure function; a list that is changed
    keeps the object path."""
    import builtins
    path = write("words.py", STR_SPLIT)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    pure = {f.name for f in result.module.functions if f.pure}
    native = ("word_count", "total", "longest", "pairs", "the_list", "big")
    assert set(native) <= pure, (pure, result.skipped)
    assert {"grown", "counts"}.isdisjoint(pure)
    compiled = pipeline.load(result)
    ref = interpreted(path)
    every = (*native, "rebinds", "last", "grown", "counts")

    def same(arg):
        for name in every:
            got, want = (_outcome(getattr(m, name), arg) for m in (compiled, ref))
            assert got == want, (name, arg, got, want)

    texts = ["", "  ", "a", "a bb  ccc", "#skip aaaa #longer b", "x" * 21 + " " + "y" * 30, "\ud55c\uad6d \U0001f600\u3000z",
             "\ud800 a", "a\0b c", "\u200b b", " ".join("w" * (i % 7) for i in range(500))]
    before = compiled.__typedpython_deopts__
    for t in texts:
        for name in native[:-1]:
            assert _outcome(getattr(compiled, name), t) == _outcome(getattr(ref, name), t), (name, t)
    assert compiled.__typedpython_deopts__ == before
    for t in (*texts, _OddStr("a b"), None, 3, b"a b", ["a b"]):      # big: past int64, redone by the interpreter
        same(t)
    fresh = compiled.the_list("a b")
    fresh.append("c")
    assert compiled.the_list("a b") == ["a", "b"]

    for fn in (lambda x: 1000, max):
        outs = []
        for m in (compiled, ref):
            with monkeypatch.context() as mp:
                mp.setattr(builtins, "len", fn)
                outs.append([_outcome(getattr(m, n), "a bb a") for n in ("word_count", "total", "longest", "pairs")])
        assert outs[0] == outs[1]

    # nothing is kept: the words, the list, also through `break` and a redo
    word = "q" * 25
    text = f"{word} b"
    compiled.total(text)
    held = sys.getrefcount(text)
    blocks = []
    for _ in range(3):
        for _ in range(2000):
            for name in native:
                getattr(compiled, name)(text)
        blocks.append(sys.getallocatedblocks())
    assert sys.getrefcount(text) == held
    assert blocks[2] - blocks[1] < 200, blocks


POWER_RETURN = """\


@compiled
def power(a: int, b: int) -> int:
    return a ** b


@compiled
def two_to(n: int) -> int:
    return 2 ** n


@compiled
def fpower(a: float, b: float) -> float:
    return a ** b


@compiled
def root(a: float) -> float:
    return a ** 0.5


@compiled
def mixed(a: int, b: float) -> float:
    return a ** -b


@compiled
def next_power(a: int, b: int) -> int:
    return power(a, b) + 1


@compiled
def append_power(out: list[object], a: int, b: int) -> None:
    out.append(power(a, b))
"""


def test_a_returned_power_passes_the_gate_and_follows_cpython(write, tmp_path):
    """#681: `return a ** b` of the declared numeric type compiles; a result of another type is CPython's own."""
    path = write("powret.py", POWER_RETURN)
    result = pipeline.compile_module(path, tmp_path / "out", cost_rule=False)
    names = {f.name for f in result.module.functions}
    assert {"power", "two_to", "fpower", "root", "next_power"} <= names, result.skipped
    compiled = pipeline.load(result)
    ref = interpreted(path)
    for name, *args in (("power", 3, 4), ("power", 2, -1), ("power", 0, -1), ("power", 0, 0), ("power", 7, 80),
                        ("two_to", 10), ("two_to", 64), ("two_to", -2),
                        ("fpower", 2.0, 0.5), ("fpower", -8.0, 1 / 3), ("fpower", 0.0, -1.0), ("fpower", 1e200, 2.0),
                        ("root", 2.0), ("root", -1.0), ("mixed", 4, 0.5), ("mixed", 0, 1.0),
                        ("next_power", 2, 3), ("next_power", 2, -1), ("next_power", 7, 80)):
        got, want = (_outcome(getattr(m, name), *args) for m in (compiled, ref))
        assert got == want, (name, args, got, want)
    for b in (3, -1, 80):
        outs = []
        for m in (compiled, ref):
            out: list[object] = []
            m.append_power(out, 7, b)
            outs.append(repr(out))
        assert outs[0] == outs[1], b


@pytest.mark.parametrize("signature, body", [
    ("a: int, b: int) -> str", "return a ** b"),
    ("a: int, b: int) -> float", "return a ** b"),
    ("a: float, b: float) -> int", "return a ** b"),
    ("a: int, b: int) -> int", "return a ** b + 1"),
    ("a: int, b: int, m: int) -> int", "return a ** b % m"),
    ("a: int, b: int) -> int", "return -(a ** b)"),
    ("a: bool, b: int) -> int", "return a ** b"),
    ("a: int, b: int) -> int", "return eval('a') ** b"),
])
def test_any_other_return_of_a_power_is_still_refused(write, signature, body):
    path = write("powbad.py", f"\n\n@compiled\ndef f({signature}:\n    {body}\n")
    assert any("any" in d.rule for d in gate.check([path], "compiled"))


def test_round_to_n_digits_is_cpythons_at_ties_and_extremes(write, tmp_path):
    """#707: round(x, n) is computed in C when it is certain of the digits; next to a tie, past 2**52 and for a nan CPython's
    own function answers. Every result must be the same double, the sign of zero included."""
    import random
    import struct
    digits = (0, 1, 2, 3, 6, 11, 17, 22, 23)
    path = write("rounds.py", "\n\n".join(
        f"@compiled\ndef r{n}(x: float) -> float:\n    return round(x, {n})\n" for n in digits))
    m = pipeline.load(pipeline.compile_module(path, tmp_path / "out", cost_rule=False))
    rnd = random.Random(707)
    xs = [0.0, -0.0, -0.3, 0.5, 1.5, 2.5, 2.675, 0.1 + 0.2, 1e308, -1e308, 5e-324, 2.0**52, 2.0**53 + 2, float("nan"),
          float("inf"), float("-inf")]
    for _ in range(4000):
        tie = (rnd.randint(-10**6, 10**6) + 0.5) / 10 ** rnd.randint(0, 8)
        xs += [tie, math.nextafter(tie, 9e9), math.nextafter(tie, -9e9), rnd.uniform(-1e3, 1e3),
               struct.unpack("d", rnd.randbytes(8))[0]]

    def bits(f, *a):
        try:
            return struct.pack("d", f(*a))
        except (OverflowError, ValueError) as error:
            return repr(error)
    for n in digits:
        f = getattr(m, f"r{n}")
        assert [x for x in xs if bits(f, x) != bits(round, x, n)] == []
