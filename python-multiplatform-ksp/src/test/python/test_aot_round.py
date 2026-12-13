"""TypedPython AOT (#443): the built-in `round`.

Before this change every call of `round` was `aot/builtin`. Design: docs/design/typedpython-aot.md 4.3.2, "round()".

Covers:
  - `round(x)` of a float: an int, a tie to the even one; NaN and the infinities raise what CPython raises;
  - `round(x, n)`, n an int constant from 0 to 30: the float CPython gives (2.675 -> 2.67, 1.005 -> 1.0, -0.0 kept),
    for the written cases and for 4000 generated values (a sum over all of them, and every 16th printed);
  - `round` of an int; a program that defines its own `round`, and a local named `round`, compile as before;
  - the refusals: a negative, computed or too large number of digits, a keyword, a bool, a str.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from typedpython import aot
from typedpython.aot import cc as cc_mod

def _write(tmp_path: Path, src: str, name: str = "prog.py") -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(src).lstrip(), encoding="utf-8")
    return p


def _run_aot(exe: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if cc_mod.sanitizing() and sys.platform.startswith("linux"):
        env["ASAN_OPTIONS"] = env.get("ASAN_OPTIONS", "") + ":detect_leaks=1"
    return subprocess.run([str(exe), *args], capture_output=True, text=True, env=env)


def _same(tmp_path: Path, src: str, args: list[str] | None = None) -> str:
    """The program built without CPython prints what CPython prints; returns that text."""
    p = _write(tmp_path, src)
    exe = aot.build(p, tmp_path / "prog_bin")
    cp = subprocess.run([sys.executable, str(p), *(args or [])], capture_output=True, text=True)
    r = _run_aot(exe, args or [])
    assert cp.returncode == 0, cp.stderr
    assert (r.returncode, r.stdout, r.stderr) == (0, cp.stdout, ""), r.stderr
    return r.stdout


def _messages(tmp_path: Path, source: str) -> str:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return "\n".join(f"{f.rule}: {f.message}" for f in raised.value.findings)


CASES = """
    import sys


    def main() -> None:
        xs: list[float] = [0.5, 1.5, 2.5, -0.5, -1.5, 2.675, 1.005, 0.125, 0.375, 1e20, 123456.789, -0.001, 0.0, -0.0,
                           1.45, 2.5e-7, 9.995, 0.1 + 0.2, 1e300, 5e-324, 4.35, 1234567.891]
        for x in xs:
            print(round(x), round(x, 0), round(x, 1), round(x, 2), round(x, 3), round(x, 6), round(x, 15), round(x, 17), round(x, 30))
        n: int = len(sys.argv)
        print(round(n), round(n, 2), round(n * 2.5), round(n / 3, 2), round(7), round(2.5) + 1)
        y: float = 10.0 / 3.0
        print(round(y, 2) + 1.0, round(y) + 1, f"{round(y, 4)}", round(-y, 3))
        try:
            print(round(float("nan")))
        except ValueError as e:
            print("ValueError", e)
        try:
            print(round(float("inf")))
        except OverflowError as e2:
            print("OverflowError", e2)
        print(round(float("nan"), 2), round(float("inf"), 2), round(-float("inf"), 0))


    if __name__ == "__main__":
        main()
"""

GENERATED = """
    def main() -> None:
        seed: int = 12345
        acc: float = 0.0
        lines: int = 0
        for i in range(4000):
            seed = (seed * 1103515245 + 12345) % 2147483648
            a: int = seed
            seed = (seed * 1103515245 + 12345) % 2147483648
            k: int = seed % 9
            x: float = (a - 1073741824) / (10.0 ** k)
            if i % 4 == 1:
                x = (a % 2000001 - 1000000) / 1000.0            # three decimals: many written ties
            elif i % 4 == 2:
                x = (a % 4001 - 2000) / 8.0                     # exact binary ties at 1, 2 and 3 digits
            elif i % 4 == 3:
                x = (a % 200001 - 100000) * 0.005
            r0: int = round(x)
            t: tuple[float, float, float, float, float] = (round(x, 0), round(x, 1), round(x, 2), round(x, 3), round(x, 7))
            acc += r0 + t[0] + t[1] + t[2] + t[3] + t[4]
            if i % 16 == 0:
                print(x, r0, t[0], t[1], t[2], t[3], t[4], round(x, 12))
                lines += 1
        print(lines, acc)


    if __name__ == "__main__":
        main()
"""

ONE = """
    import sys


    DEF


    def main() -> None:
        x: float = 2.5
        n: int = len(sys.argv)
        print(CALL)


    if __name__ == "__main__":
        main()
"""


NOTHING = "def spare() -> int:\n        return 0"            # (a module-level `pass` is not a program statement)


def _one(definition: str, call: str) -> str:
    return ONE.replace("    DEF", "    " + definition).replace("CALL", call)


def test_the_written_cases_print_what_cpython_prints(tmp_path: Path):
    out = _same(tmp_path, CASES).splitlines()
    assert out[0] == "0 0.0 0.5 0.5 0.5 0.5 0.5 0.5 0.5"         # round(0.5) is 0: a tie goes to the even int
    assert out[1].startswith("2 2.0 1.5 ") and out[2].startswith("2 2.0 2.5 ")
    assert out[5] == "3 3.0 2.7 2.67 2.675 2.675 2.675 2.675 2.675"   # 2.675 is below the tie in binary
    assert out[3].startswith("0 -0.0 -0.5 ")                    # the sign of a zero is kept
    assert out[-3] == "ValueError cannot convert float NaN to integer"
    assert out[-2] == "OverflowError cannot convert float infinity to integer"
    assert out[-1] == "nan inf -inf"


def test_generated_values_print_what_cpython_prints(tmp_path: Path):
    out = _same(tmp_path, GENERATED).splitlines()
    assert len(out) == 251 and out[-1].startswith("250 ")


def test_a_program_with_its_own_round_compiles_as_before(tmp_path: Path):
    assert _same(tmp_path, _one("def round(x: float) -> float:\n        return x + 100.0", "round(x)")) == "102.5\n"


def test_a_local_named_round_is_a_local(tmp_path: Path):
    src = ONE.replace("    DEF", "    " + NOTHING).replace("x: float = 2.5", "round: float = 2.5").replace("CALL", "round + n")
    assert _same(tmp_path, src) == "3.5\n"


@pytest.mark.parametrize("call, words", [
    ("round(x, -1)", "an int constant from 0 to 30"),
    ("round(x, n)", "an int constant from 0 to 30"),
    ("round(x, 31)", "an int constant from 0 to 30"),
    ("round(x, None)", "an int constant from 0 to 30"),
    ("round(x, ndigits=2)", "aot/keyword"),
    ("round(x, 2, 3)", "round() takes a number, and optionally a number of digits"),
    ("round(n > 0)", "round() of a bool is not in the AOT mode"),
    ("round('a')", "round() of a str is not in the AOT mode"),
])
def test_what_is_not_built_is_one_finding(tmp_path: Path, call: str, words: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, _one(NOTHING, call)))
    found = [f"{f.rule}: {f.message}" for f in raised.value.findings if "the call of main" not in f.message]
    assert len(found) == 1 and words in found[0], found
