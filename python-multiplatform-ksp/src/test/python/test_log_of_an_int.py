"""`math.log`, `log2` and `log10` of an int: CPython's message for an int that is not positive, and (AOT mode) its answer for one
too large for a float. Found by `@spec` (#736). Red before: 'got 0.0' at the end of the message, and an OverflowError."""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

from typedpython import aot

BUILTIN = "import builtins; builtins.compiled = lambda f: f\n"

PROGRAM = """
    import math


    def logs(n: int) -> str:
        return repr(math.log(n)) + " " + repr(math.log2(n)) + " " + repr(math.log10(n))


    def message(n: int, x: float, which: int) -> str:
        try:
            if which == 0:
                return repr(math.log(n))
            if which == 1:
                return repr(math.log2(n))
            if which == 2:
                return repr(math.log10(n))
            if which == 3:
                return repr(math.log(float(n)))
            return repr(math.log(x))
        except ValueError as e:
            return str(e)
        except OverflowError as e:
            return "overflow: " + str(e)


    def told() -> float:
        print("evaluated")
        return 1.0


    def order(n: int) -> None:
        try:
            print(float(n) + told())
        except OverflowError as e:
            print(e)
        try:
            print(n + told())
        except OverflowError as e:
            print(e)


    def main() -> None:
        order(5)
        order(2 ** 1024)                    # float(n) fails before told() runs, `n + ` after it
        for which in range(5):
            print(message(0, 0.0, which), message(-5, -5.0, which), message(-2 ** 70, -1.5, which), message(8, 8.0, which))
        print(message(2 ** 1024, 1.0, 3))
        n = 3
        for i in range(60):
            n = n * n + i if i < 13 else n // 3 ** 20 + i
            print(logs(n))
        ks = [1, 2, 60, 62, 63, 64, 1023, 1024, 1025, 3000]
        for k in ks:
            print(logs(2 ** k), logs(2 ** k - 1), logs(2 ** k + 1))
        print(logs(2 ** 1024 - 2 ** 970), logs(2 ** 1024 - 2 ** 970 - 1), logs(2 ** 2048 - 2 ** 1900))


    if __name__ == "__main__":
        main()
"""


def test_an_aot_program_prints_what_cpython_prints(tmp_path: Path):
    p = tmp_path / "prog.py"
    p.write_text(textwrap.dedent(PROGRAM).lstrip())
    exe = aot.build(p, tmp_path / "bin")
    want = subprocess.run([sys.executable, str(p)], capture_output=True, text=True, check=True).stdout
    got = subprocess.run([str(exe)], capture_output=True, text=True)
    assert (got.returncode, got.stderr) == (0, "")
    assert got.stdout.splitlines() == want.splitlines()


def test_the_default_mode_has_the_message_too(tmp_path: Path):
    """A module function with an int parameter: math.log runs natively on the converted int."""
    from typedpython import pipeline
    p = tmp_path / "logs_mod.py"
    p.write_text(textwrap.dedent("""
        import math


        @compiled
        def total(n: int, k: int) -> float:
            t = 0.0
            for i in range(k):
                t += math.log(n) + math.log(float(n + i))
            return t


        @compiled
        def of_float(x: float, k: int) -> float:
            t = 0.0
            for i in range(k):
                t += math.log(x)
            return t
    """).lstrip())
    r = pipeline.compile_module(p, tmp_path / "out")
    assert r.extension is not None and not r.skipped, r.skipped
    run = subprocess.run([sys.executable, "-c", BUILTIN + textwrap.dedent("""
        import math, sys
        import importlib.util as u
        s = u.spec_from_file_location("logs_mod", sys.argv[1]); m = u.module_from_spec(s); s.loader.exec_module(m)
        assert m.total(7, 1) == math.log(7) + math.log(7.0)
        for f, a in ((m.total, 0), (m.total, -3), (m.of_float, 0.0), (m.of_float, -3.5)):
            try:
                f(a, 1)
            except ValueError as e:
                got = str(e)
            try:
                math.log(a)
            except ValueError as e:
                assert got == str(e), (got, str(e))
    """), str(r.extension)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
